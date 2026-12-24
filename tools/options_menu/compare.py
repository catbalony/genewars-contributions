#!/usr/bin/env python3
"""Compare the options menu in bio/src/ifcoptions.cpp with the original July 1996 beta machine code.

Both sides run in one CPU emulator over the memory image of the July executable:
  * original: the machine code of the five menu functions, the constructor and BioGame::ReadName;
  * C++: this checkout's ifcoptions.cpp and bioeng.cpp, compiled to 32-bit objects. Every game variable they use is
    bound to that variable's July address, so a wrong structure offset shows up as a difference.
Every other function is replaced, on both sides, by the same recorder, which returns values chosen for the case.
After each case the ordered calls and arguments, all game data, the buffers and every menu field must be equal.
The replaced functions themselves are not tested. See README.md.
"""
import argparse, hashlib, json, os, random, re, struct, subprocess, sys, tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import capstone
    import unicorn as uc
    from unicorn import x86_const as X
    import ziglang  # noqa: F401  (the compiler, run as a program)
except ImportError as e:
    sys.exit('%s. Run: python -m pip install -r requirements.txt' % e)

UP = Path(__file__).resolve().parents[2]
JULY_SHA256 = '824bcf84a6bff6f3b98ec8eb94e376b37ee55eb0a2fa1dbbb3d4a3b6f3249d1e'
EXE = OUT = None  # set from the command line, also in the worker processes
FLAGS = ['-std=gnu++14', '-target', 'x86-windows-gnu', '-O0', '-fpack-struct=1', '-fshort-enums', '-fno-sanitize=all', '-fno-stack-protector', '-fno-builtin', '-fno-rtti', '-fno-exceptions',
         '-include', 'stddef.h', '-w', '-g0']
CODE, DATA = 0x10000, 0x110000
OPT, OPTBASE = DATA + 0x91480, 0x130
CXX, STUB, HEAP, STACK, END = 0x5000000, 0x6000000, 0x7000000, 0x4000000, 0x6FF0000
COBJ = 0x5800000
MENU = {'PlugIn': (0x18358, 0x184f4), 'PullOut': (0x184f4, 0x185d1), 'Draw': (0x185d1, 0x18a29), 'Update': (0x18a29, 0x18fb2), 'Find': (0x18fb2, 0x19029), 'ReadName': (0x8a455, 0x8a4bb)}
TABLE = (0x18f64, 0x18f8c)
NATIVE = [*MENU.values(), (0x5e5bc, 0x5e640 + 0x40), (0x156ac, 0x156ac + 0x80), (0x49d0, 0x4a80), (0xb9d0, 0xba34)]
ENTRY = {'PlugIn': '__ZN10IFCOptions6PlugInEv', 'PullOut': '__ZN10IFCOptions7PullOutEv', 'Draw': '__ZN10IFCOptions4DrawEv', 'Update': '__ZN10IFCOptions6UpdateEv'}
# July data offsets (object 3); the three interface objects are bound to their IFCBase part, which upstream keeps at offset 0
VARS = {'MyGDelay': 0x15f0d, 'MyGY': 0x9a714, 'MyGadgets': 0x9a700, '_ZN7IFCBase14fullCopyToVRAME': 0x19fd0, '_ZN7IFCBase5gadIDE': 0x1a002, '_ZN7IFCBase6plugInE': 0x19fc4,
        '_ZN7IFCBase7pullOutE': 0x19fc8, 'b_screen': 0x19470, 'bio': 0x1c39c, 'colour_lookup': 0x92360, 'config': 0x1beec, 'control': 0x1beb8, 'currentIFC': 0x19fc0,
        'font_info': 0x92460, 'fullUpdate': 0x92542, 'ghost_table': 0x9af44, 'helper': 0x8c118, 'ifcLoseLevel': 0x91428, 'ifcOptions_gads': 0xb8f0, 'ifcPls': 0x913bb,
        'ifcTitle': 0x900cd, 'lbDisplay': 0x963d0, 'localPlayer': 0x1bdb0, 'mouseDebug': 0x1a010, 'runFlags': 0x1bfa4, 'scratch': 0x19478, 'screenLock': 0x79324,
        'snd': 0x7a528, 'strings': 0x1947c, 'textEntry': 0x8fd38}
# july name: (object name, takes this, argument kinds, return kind).  Kinds: b/w/i = 1/2/4 significant bytes, p = pointer, s = path text, t = file table.
CALLS = {
    'SoundManager::IsCDPlaying': ('_ZN12SoundManager11IsCDPlayingEv', 1, '', 'b'), 'Config::CDToSegment': ('_ZN6Config11CDToSegmentE13ConfigInstall', 1, 'i', 'v'),
    'LbDataLoadAll_': ('LbDataLoadAll', 0, 't', 'i'), 'LbDataFreeAll_': ('LbDataFreeAll', 0, 't', 'i'), 'LbFileLoadAt_': ('LbFileLoadAt', 0, 'sp', 'i'),
    'InitMyAnimBank': ('InitMyAnimBank', 0, 'p', 'i'), 'PrepMyGadgets': ('PrepMyGadgets', 0, 'ppp', 'i'), 'FreeMyGadgets': ('FreeMyGadgets', 0, 'p', 'v'),
    'ScreenLockHandler::NestLock': ('_ZN17ScreenLockHandler8NestLockEv', 1, '', 'i'), 'ScreenLockHandler::NestUnlock': ('_ZN17ScreenLockHandler10NestUnlockEv', 1, '', 'i'),
    'BlastScreens': ('_Z12BlastScreensv', 0, '', 'v'), 'Config::InsertInstallDir': ('_ZN6Config16InsertInstallDirEPc', 1, 's', 'i'),
    'Config::IsCurrentDriveCDROM': ('_ZN6Config19IsCurrentDriveCDROMEv', 1, '', 'b'), 'Config::SetToCDROM': ('_ZN6Config10SetToCDROMEv', 1, '', 'v'),
    'SoundManager::StopCD': ('_ZN12SoundManager6StopCDEv', 1, '', 'v'), 'LbPaletteFade_': ('LbPaletteFade', 0, 'pbb', 'i'),
    'Config::SetToInstallDrive': ('_ZN6Config17SetToInstallDriveEv', 1, '', 'v'), 'SoundConfig::Write': ('_ZN11SoundConfig5WriteEPc', 1, 's', 'v'),
    'RefreshFromBScreenNormal': ('_Z24RefreshFromBScreenNormalv', 0, '', 'v'), 'SetTxtWindow': ('SetTxtWindow', 0, 'iiii', 'v'), 'DrawFont': ('DrawFont', 0, 'piip', 'i'),
    'DrawMyFrameHR': ('DrawMyFrameHR', 0, 'wwp', 'v'), 'LbScreenSetGraphicsWindow_': ('LbScreenSetGraphicsWindow', 0, 'iiii', 'i'),
    'FontStringWidth': ('FontStringWidth', 0, 'pp', 'i'), 'LbDrawBox_': ('LbDrawBox', 0, 'iiiib', 'i'), 'SetRefreshZones': ('_Z15SetRefreshZonesllllh', 0, 'iiiib', 'v'),
    'UpdateMyMinSprite2': ('_Z18UpdateMyMinSprite2P8MySpriteP11MyMinSprite', 0, 'pp', 'i'), 'GetSoundActive_': ('GetSoundActive', 0, '', 'B'),
    'DrawFontCentered': ('DrawFontCentered', 0, 'piip', 'i'), 'GetCDVolume_': ('GetCDVolume', 0, '', 'C'), 'DrawRangeHSprite': ('DrawRangeHSprite', 0, 'wwwwiipp', 'v'),
    'GetCurrentSoundMasterVolume_': ('GetCurrentSoundMasterVolume', 0, '', 'i'), 'HelpDraw::SetColors': ('_ZN8HelpDraw9SetColorsEhhhh', 1, 'bbbb', 'v'),
    'DrawAllMyGadgets': ('DrawAllMyGadgets', 0, '', 'v'), 'CheckMyGadgetsOnly': ('CheckMyGadgetsOnly', 0, '', 'w'),
    'TextEntry::PressedReturn': ('_ZN9TextEntry13PressedReturnEv', 1, '', 'b'), 'TextEntry::PressedEscape': ('_ZN9TextEntry13PressedEscapeEv', 1, '', 'b'),
    'TextEntry::SetupText': ('_ZN9TextEntry9SetupTextEPchh', 1, 'pbb', 'v'), 'BioGame::Write': ('_ZN7BioGame5WriteEPch', 1, 'sb', 'b'),
    'BioGame::Read': ('_ZN7BioGame4ReadEPchaP6Player', 1, 'sbbp', 'b'), 'StopMusic_': ('StopMusic', 0, '', 'v'), 'StopAllSamples_': ('StopAllSamples', 0, '', 'v'),
    'LoadSounds_': ('LoadSounds', 0, 'b', 'i'), 'IFCBase::NewInterface': ('_ZN7IFCBase12NewInterfaceERS_', 1, 'p', 'v'), 'GenerateBlockTable': ('_Z18GenerateBlockTablev', 0, '', 'v'),
    'IFCPlanetside::ResetForNewGame': ('_ZN13IFCPlanetside15ResetForNewGameEv', 1, '', 'v'), 'SoundManager::Sound': ('_ZN12SoundManager5SoundEh8SampleIDhhhjh', 1, 'bibbbib', 'v'),
    'SwitchOffSound_': ('SwitchOffSound', 0, '', 'v'), 'SwitchOnSound_': ('SwitchOnSound', 0, '', 'v'), 'SetCDVolume_': ('SetCDVolume', 0, 'b', 'v'),
    'SetSoundMasterVolume_': ('SetSoundMasterVolume', 0, 'i', 'v'), 'LbFileOpen_': ('LbFileOpen', 0, 'sb', 'i'), 'LbFileRead_': ('LbFileRead', 0, 'ipi', 'i'),
    'LbFileClose_': ('LbFileClose', 0, 'i', 'i'),
}
# July addresses (object 1 offsets) of the functions the menu calls
TARGETS = {
    0xb52e: 'TextEntry::SetupText', 0xb690: 'TextEntry::PressedEscape', 0xb6d0: 'TextEntry::PressedReturn', 0xb74c: 'Config::CDToSegment',
    0xb78c: 'Config::SetToInstallDrive', 0xb7b4: 'Config::SetToCDROM', 0xb8e4: 'ScreenLockHandler::NestUnlock', 0xb948: 'ScreenLockHandler::NestLock',
    0xba54: 'IFCBase::NewInterface', 0xbb3c: 'HelpDraw::SetColors', 0x1902c: 'Config::IsCurrentDriveCDROM', 0x1906c: 'Config::InsertInstallDir',
    0x1909c: 'SoundManager::IsCDPlaying', 0x2416c: 'IFCPlanetside::ResetForNewGame', 0x24ef9: 'DrawRangeHSprite', 0x37ae9: 'SoundManager::StopCD',
    0x38c9e: 'SoundManager::Sound', 0x578f1: 'GenerateBlockTable', 0x619b0: 'SetTxtWindow', 0x61bed: 'FontStringWidth', 0x61f34: 'DrawFontCentered', 0x61f77: 'DrawFont',
    0x63e1c: 'BlastScreens', 0x64aed: 'RefreshFromBScreenNormal', 0x89bfa: 'SoundConfig::Write', 0x8a05c: 'BioGame::Write', 0x8a4bb: 'BioGame::Read',
    0x92b07: 'SetRefreshZones', 0x93536: 'UpdateMyMinSprite2', 0x939a2: 'sprintf_', 0x93a1d: 'memcpy_', 0x93c30: 'LbScreenSetGraphicsWindow_', 0x93e60: 'DrawMyFrameHR',
    0x96378: 'LbDataLoadAll_', 0x96468: 'LbDataFreeAll_', 0x9656c: 'LbFileLoadAt_', 0x97290: 'InitMyAnimBank', 0x975d0: 'PrepMyGadgets', 0x976e0: 'FreeMyGadgets',
    0x97880: 'DrawAllMyGadgets', 0x97a80: 'CheckMyGadgetsOnly', 0x98ac0: 'LbPaletteFade_', 0xa1320: 'LbFileOpen_', 0xa13fc: 'LbFileClose_', 0xa1498: 'LbFileRead_',
    0xa39d0: 'LbDrawBox_', 0xa3b30: 'StopMusic_', 0xa3be0: 'LoadSounds_', 0xa4ac0: 'StopAllSamples_', 0xa5fb0: 'GetSoundActive_', 0xa6010: 'GetCurrentSoundMasterVolume_',
    0xa64a0: 'SetCDVolume_', 0xa64d0: 'GetCDVolume_', 0xa6681: 'strcpy_', 0xa66a0: 'SwitchOffSound_', 0xa66d0: 'SwitchOnSound_', 0xa6750: 'SetSoundMasterVolume_',
}
LIBC = {'memcpy_': 'memcpy', 'strcpy_': 'strcpy', 'sprintf_': 'sprintf'}  # modelled, not recorded: their effect is in the compared memory
FIELDS = {'selectedSlot': (4, 1), 'anb': (5, 4), 'previousIFC': (9, 4), 'gad': (13, 4), 'spr': (17, 4), 'sprites': (21, 4), 'slotUsed': (25, 8), 'slotNames': (33, 256), 'mMs': (289, 5),
          'saveTextEntrySlot': (294, 1), 'savePausedState': (295, 1), 'paletteSetMode': (OPTBASE, 1), 'paletteSet': (OPTBASE + 1, 1), 'palette': (OPTBASE + 2, 4)}
PAUSE = OPTBASE + 6
S = {'anb': HEAP, 'spr': HEAP + 0x1000, 'sprites': HEAP + 0x2000, 'pal': HEAP + 0x3000, 'space': HEAP + 0x4000, 'scratch': HEAP + 0x5000, 'path': HEAP + 0x7000, 'bscreen': HEAP + 0x10000, 'wscreen': HEAP + 0x60000}
SCREEN, HEAPSIZE = 640 * 480, 0x100000
FAULTS = {
    'slider origin': ('MMouseX - 169', 'MMouseX - 168'), 'slider scale': ('(lbDisplay.MMouseX - 338) / 116', '(lbDisplay.MMouseX - 338) / 117'), 'slider clamp removed': ('if ( pos < 0 )', 'if ( pos < -99999 )'),
    'row height': ('- ifcOptions_gads[6].y) / 12', '- ifcOptions_gads[6].y) / 13'), 'save writes at once': ('textEntry.SetupText(this->slotNames[this->selectedSlot], 15, 0);', 'bio.Write((char *)scratch);'),
    'load ignores empty slot': ('if ( this->slotUsed[this->selectedSlot] )\n    {\n      sprintf', 'if ( 1 )\n    {\n      sprintf'), 'cursor blink phase': ('& 7) < 4', '& 7) < 5'),
    'wrong button sound': ('S_POPGUN', 'S_BUTTON4'), 'pause not restored': ('runFlags.Paused = this->savePausedState;', ''), 'network game paused': ('if ( !runFlags.Network )', ''),
    'font colour order': ('PenColour = colour_lookup[1]', 'PenColour = colour_lookup[0]'), 'abandon target swapped': ('NewInterface(ifcLoseLevel)', 'NewInterface(ifcTitle)'),
    'caption missing': ('  DrawFontCentered(&font_info[5], 311, 178, strings[282]);\n', ''), 'escape saves': ('else if ( textEntry.PressedEscape() )\n    {', 'else if ( textEntry.PressedEscape() )\n    {\n      bio.Write((char *)scratch);'),
    'music flag cleared only': ('MusicOn ^= 1', 'MusicOn = 0'), 'seven slots scanned': ('for ( i = 0; i < 8; i++ )\n  {\n    sprintf', 'for ( i = 0; i < 7; i++ )\n  {\n    sprintf'),
}


def need(ok, why):
    if not ok:
        raise SystemExit('OPTREPLAY: ' + str(why))


def load_july(path):
    """The LE objects of the July executable at their preferred addresses, relocated: {index: (address, bytes)}."""
    data = Path(path).read_bytes()
    need(hashlib.sha256(data).hexdigest() == JULY_SHA256, 'not the July beta GW.EXE (gw-genewars-beta2-jul_1996.exe in genewars-re-helpers)')
    u32 = lambda at: struct.unpack_from('<I', data, at)[0]
    h = u32(0x3c)
    need(data[h:h + 2] == b'LE' and u32(h + 0x28) == 4096, 'unexpected executable header')
    pages, last = u32(h + 0x14), u32(h + 0x2c)
    objects = [struct.unpack_from('<5I', data, h + u32(h + 0x40) + 24 * i) for i in range(u32(h + 0x44))]  # size, address, flags, first page, pages
    images = [bytearray(o[0]) for o in objects]
    fixpages, records = h + u32(h + 0x68), h + u32(h + 0x6c)
    for k, (size, addr, _, first, count) in enumerate(objects):
        for j in range(count):
            page = first + j
            used = min(4096, size - 4096 * j, last if page == pages else 4096)
            at = u32(h + 0x80) + 4096 * (page - 1)
            images[k][4096 * j:4096 * j + used] = data[at:at + used]
    for k, (size, addr, _, first, count) in enumerate(objects):
        for j in range(count):
            pos, end = (records + u32(fixpages + 4 * (first + j - 1 + n)) for n in (0, 1))
            while pos < end:
                kind, flags, where, target = struct.unpack_from('<BBhB', data, pos)
                need(kind in (5, 7) and flags & 0xef == 0, 'unexpected fixup record %x %x' % (kind, flags))
                value = struct.unpack_from('<I' if flags & 0x10 else '<H', data, pos + 5)[0]
                pos += 9 if flags & 0x10 else 7
                at = 4096 * j + where
                new = struct.pack('<I', value + objects[target - 1][1]) if kind == 7 else struct.pack('<H', value)  # 5: offset inside a 16-bit object
                for n, byte in enumerate(new):  # a fixup may start on the page before
                    if 0 <= at + n < size:
                        images[k][at + n] = byte
            need(pos == end, 'fixup page not consumed')
    return {k + 1: (o[1], bytes(images[k])) for k, o in enumerate(objects)}


def decoder():
    return capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_32)


def compile_(src, obj):
    inc = [x for d in ('bio', 'bflibrary', 'bfmydraw', 'bfnet2lib', 'bfsoundlib', 'smacklib') for x in ('-I', str(UP / d / 'include'))]
    r = subprocess.run([sys.executable, '-m', 'ziglang', 'c++', *FLAGS, *inc, '-c', str(src), '-o', str(obj)], capture_output=True, text=True, errors='replace', timeout=110)
    need(r.returncode == 0, r.stderr[-1500:])
    return obj.read_bytes()


def coff(data):
    machine, nsec, _, symoff, nsym, opt, _ = struct.unpack_from('<HHIIIHH', data, 0)
    need(machine == 0x14c, 'not an i386 object')
    strings = symoff + 18 * nsym

    def text(raw):
        if raw[:4] == bytes(4):
            at = strings + struct.unpack_from('<I', raw, 4)[0]
            return data[at:data.index(0, at)].decode()
        return raw.rstrip(bytes(1)).decode()

    syms, i = {}, 0
    while i < nsym:
        raw = data[symoff + 18 * i:symoff + 18 * i + 18]
        value, sec, _, storage, aux = struct.unpack_from('<IhHBB', raw, 8)
        syms[i] = (text(raw[:8]), value, sec, storage)
        i += 1 + aux
    secs = []
    for k in range(nsec):
        at = 20 + opt + 40 * k
        size, ptr, rel = struct.unpack_from('<III', data, at + 16)
        nrel, = struct.unpack_from('<H', data, at + 32)
        flags, = struct.unpack_from('<I', data, at + 36)
        secs.append((data[at:at + 8].rstrip(bytes(1)).decode(), bytes(size) if flags & 0x80 else data[ptr:ptr + size], flags, [struct.unpack_from('<IIH', data, rel + 10 * r) for r in range(nrel)]))
    return secs, syms


class Program:
    """The linked C++ side: objects placed at CXX, game variables at their July addresses, all calls at stand-ins."""

    def __init__(self, objects, stubs):
        self.stubs, where, self.names = stubs, [], {}
        self.image, at = bytearray(0x100000), 0
        parsed = [coff(o) for o in objects]
        for secs, syms in parsed:
            bases = []
            for name, raw, flags, _ in secs:
                at = (at + 15) & ~15
                bases.append(at)
                if not flags & 0x02000A00:  # not debug or linker-information sections
                    self.image[at:at + len(raw)] = raw
                    at += len(raw)
            where.append(bases)
            for name, value, sec, storage in syms.values():
                if sec > 0 and storage == 2:
                    self.names.setdefault(name, CXX + bases[sec - 1] + value)
        self.unresolved = set()
        for (secs, syms), bases in zip(parsed, where):
            for (name, raw, flags, rels), base in zip(secs, bases):
                if flags & 0x02000A00:
                    continue
                for off, index, kind in rels:
                    sname, value, sec, storage = syms[index]
                    target = CXX + bases[sec - 1] + value if sec > 0 and storage != 2 else self.resolve(sname)
                    old, = struct.unpack_from('<I', self.image, base + off)
                    need(kind in (6, 20), 'relocation %d in %s' % (kind, name))
                    new = old + target if kind == 6 else old + target - (CXX + base + off + 4)
                    struct.pack_into('<I', self.image, base + off, new & 0xffffffff)
            if bases is where[0]:
                self.menu_unresolved = set(self.unresolved)

    def resolve(self, name):
        bare = name[1:]
        if name in self.names and bare not in self.stubs:  # upstream's empty Read and Write bodies are stood in for
            return self.names[name]
        if bare in VARS:
            return DATA + VARS[bare]
        if bare == 'ifcOptions':
            return COBJ
        if bare in self.stubs:
            return self.stubs[bare]
        self.unresolved.add(name)
        return self.stubs['?']


class Bench:
    def __init__(self):
        self.objs = load_july(EXE)
        self.julystub = {CODE + a: n for a, n in TARGETS.items()}
        self.stubs, self.stubname = {'?': STUB}, {STUB: '?'}
        for k, (jn, spec) in enumerate([*CALLS.items(), *((j, (c, 0, '', '')) for j, c in LIBC.items()), ('memset_', ('memset', 0, '', ''))]):
            self.stubs[spec[0]] = STUB + 16 * (k + 1)
            self.stubname[STUB + 16 * (k + 1)] = jn
        mu = self.mu = uc.Uc(uc.UC_ARCH_X86, uc.UC_MODE_32)
        mu.mem_map(0, 0x200000)
        for base, size in ((CXX, 0x100000), (COBJ, 0x1000), (STUB, 0x1000), (HEAP, HEAPSIZE), (STACK, 0x10000), (END, 0x1000)):
            mu.mem_map(base, size)
        for a, raw in self.objs.values():
            mu.mem_write(a, raw)
        mu.hook_add(uc.UC_HOOK_CODE, self.step)
        self.seen = set()
        self.data0 = self.objs[3][1]
        self.layout = None

    # ---- memory helpers
    def rd(self, a, n): return bytes(self.mu.mem_read(a, n))
    def r32(self, a): return struct.unpack('<I', self.rd(a, 4))[0]
    def w32(self, a, v): self.mu.mem_write(a, struct.pack('<I', v & 0xffffffff))

    def cstr(self, a):
        raw = self.rd(a, 128)
        return raw[:raw.index(0)] if 0 in raw else raw

    def ptr(self, v):
        """One spelling for a pointer on both sides."""
        obj, size = (OPT, 315) if self.july else (COBJ, 0x400)
        if obj <= v < obj + size:
            if v == obj + (OPTBASE if self.july else 0):
                return 'menu:base'
            for f, (j, n) in FIELDS.items():
                at = j if self.july else self.layout[f]
                if at <= v - obj < at + n:
                    return 'menu.%s+%d' % (f, v - obj - at)
            return 'menu+?%x' % (v - obj)
        if STACK <= v < STACK + 0x10000:
            return 'stack'
        return v

    # ---- execution
    def step(self, mu, addr, size, _):
        if CXX <= addr < COBJ:
            return self.seen.add(addr)
        if self.july and addr in self.julystub:
            return self.stand_in(self.julystub[addr])
        if STUB <= addr < STUB + 0x1000:
            return self.stand_in(self.stubname[addr])
        if self.july and any(a <= addr - CODE < b for a, b in NATIVE):
            return self.seen.add(addr)
        if addr != END:
            self.error = 'left the menu at %x' % addr
            mu.emu_stop()

    def stand_in(self, name):
        mu, sp = self.mu, self.mu.reg_read(X.UC_X86_REG_ESP)
        back = self.r32(sp)
        if name == '?':
            self.error = 'unbound function'
            return mu.emu_stop()
        obj, this, kinds, ret = (None, 0, {'memcpy_': 'ppi', 'strcpy_': 'pp', 'sprintf_': 'ppi', 'memset_': 'pii'}[name], 'i') if name in LIBC or name == 'memset_' else CALLS[name]
        total = this + len(kinds)
        if self.july and name != 'sprintf_':
            regs = [mu.reg_read(r) for r in (X.UC_X86_REG_EAX, X.UC_X86_REG_EDX, X.UC_X86_REG_EBX, X.UC_X86_REG_ECX)][:total]
            args = regs + [self.r32(sp + 4 + 4 * i) for i in range(total - len(regs))]
            pop = 4 * (total - len(regs))
        else:
            args = ([mu.reg_read(X.UC_X86_REG_ECX)] if this else []) + [self.r32(sp + 4 + 4 * i) for i in range(len(kinds))]
            pop = 4 * len(kinds) if this else 0
        if name in LIBC or name == 'memset_':  # memset: only upstream's implicit base initialisation uses it
            value = self.libc(name, args)
        else:
            shown = []
            if this:
                own = self.ptr(args[0])
                if name == 'IFCPlanetside::ResetForNewGame':
                    own = 'planetside' if args[0] == DATA + (0x90e98 if self.july else VARS['ifcPls']) else own
                shown.append(own)
            for k, v in zip(kinds, args[this:]):
                shown.append(v & 0xff if k == 'b' else v & 0xffff if k == 'w' else v if k == 'i' else self.ptr(v) if k == 'p'
                             else self.cstr(v).replace(b'\\', b'/').decode('latin1') if k == 's' else self.table(v, name))
            self.trace.append((name, *shown))
            value = self.effect(name, args[this:])
        junk = self.junk.getrandbits(32)
        width = {'b': 0xff, 'w': 0xffff, 'i': 0xffffffff, 'v': 0}.get(ret)
        if width is None:  # a char in July, declared int upstream: only the low byte is meaningful to the original caller
            low = value & 0xff
            value = (junk & ~0xff | low) if self.july else (low - 256 if ret == 'C' and low > 127 else low)
        else:
            value = value & width | junk & ~width
        mu.reg_write(X.UC_X86_REG_EAX, value & 0xffffffff)
        if not self.july:  # free for the callee under the C++ side's convention
            mu.reg_write(X.UC_X86_REG_ECX, self.junk.getrandbits(32))
            mu.reg_write(X.UC_X86_REG_EDX, self.junk.getrandbits(32))
        mu.reg_write(X.UC_X86_REG_ESP, sp + 4 + pop)
        mu.reg_write(X.UC_X86_REG_EIP, back)

    def table(self, at, name):
        rows = []
        for n in range(8):
            raw = self.rd(at + 44 * n, 44)
            text = raw[:28].split(b'\0')[0]
            start, end, length, flags, spare = struct.unpack('<IIIHH', raw[28:])
            rows.append((text.replace(b'\\', b'/').decode('latin1'), self.ptr(start), end, length, flags, spare))
            if not text:
                break
            if name == 'LbDataLoadAll_':
                self.w32(start, S['anb'] if text.endswith(b'anb') else S['pal'])
        return tuple(rows)

    def libc(self, name, a):
        if name == 'memcpy_':
            self.mu.mem_write(a[0], self.rd(a[1], a[2]))
        elif name == 'memset_':
            self.mu.mem_write(a[0], bytes([a[1] & 0xff]) * a[2])
        elif name == 'strcpy_':
            self.mu.mem_write(a[0], self.cstr(a[1]) + bytes(1))
        else:
            value = a[2] - (1 << 32) if a[2] >> 31 else a[2]
            self.mu.mem_write(a[0], self.cstr(a[1]).replace(b'\\', b'/').replace(b'%d', b'%d' % value) + bytes(1))
        return a[0]

    def effect(self, name, a):
        c = self.case
        if name == 'Config::InsertInstallDir':
            self.mu.mem_write(S['path'], b'C:/GW/' + self.cstr(a[0]) + bytes(1))
            return S['path']
        if name == 'LbFileOpen_':
            slot = int(re.search(rb'save(\d+)\.sav', self.cstr(a[0]))[1])
            return 5 + slot if c['files'][slot] else -1
        if name == 'LbFileRead_':
            fill = b'\x36\x53\x05\x00' if a[2] == 4 else (b'Game %d of %d' % (a[0], c['n'])).ljust(16, b'\0')
            self.mu.mem_write(a[1], fill[:a[2]])
            return a[2]
        return c['returns'].get(name, 0) & 0xffffffff

    def call(self, entry, this, regs=()):
        mu = self.mu
        self.trace, self.error = [], None
        mu.mem_write(STACK, bytes([self.junk.getrandbits(8)]) * 0x10000)
        sp = STACK + 0xf000
        if self.july:
            mu.reg_write(X.UC_X86_REG_EAX, this)
            for r, v in zip((X.UC_X86_REG_EDX, X.UC_X86_REG_EBX), regs):
                mu.reg_write(r, v)
        else:
            mu.reg_write(X.UC_X86_REG_ECX, this)
            for v in reversed(regs):
                sp -= 4
                self.w32(sp, v)
        sp -= 4
        self.w32(sp, END)
        mu.reg_write(X.UC_X86_REG_ESP, sp)
        try:
            mu.emu_start(entry, END, count=200000)
        except uc.UcError as e:
            self.error = '%s at %x' % (e, mu.reg_read(X.UC_X86_REG_EIP))
        if not self.error and mu.reg_read(X.UC_X86_REG_EIP) != END:
            self.error = 'did not return'
        return self.trace, self.error

    # ---- one case on one side
    def seed(self, side, program, case):
        self.july, self.case, self.junk = side == 'july', case, random.Random(case['n'] * 2 + (side == 'july'))
        self.mu.mem_write(DATA, case['data'])
        self.mu.mem_write(HEAP, case['heap'])
        if self.july:
            self.mu.mem_write(OPT, self.jobj)
        else:
            self.mu.mem_write(CXX, bytes(program.image[:0x20000]))
            self.mu.mem_write(COBJ, self.cobj)
        for f, raw in case['fields'].items():
            self.mu.mem_write((OPT + FIELDS[f][0]) if self.july else COBJ + self.layout[f], raw)

    def state(self):
        out = {}
        for f, (j, n) in FIELDS.items():
            raw = self.rd(OPT + j if self.july else COBJ + self.layout[f], n)
            out[f] = self.ptr(struct.unpack('<I', raw)[0]) if f == 'previousIFC' else raw
        out['canPause'] = self.rd(OPT + PAUSE if self.july else COBJ + self.layout['canPause'], 1)[0] & 1
        cur = VARS['currentIFC']
        data = bytearray(self.rd(DATA, len(self.data0)))
        out['currentIFC'] = self.ptr(struct.unpack_from('<I', data, cur)[0])
        data[cur:cur + 4] = bytes(4)
        data[OPT - DATA:OPT - DATA + 315] = bytes(315)
        out['data'], out['heap'] = bytes(data), self.rd(HEAP, HEAPSIZE)
        return out

    def construct(self, program):
        """Run both constructors once and compare every field they set."""
        zero = {'n': 0, 'data': self.data0, 'heap': bytes(HEAPSIZE), 'fields': {}, 'returns': {}, 'files': [0] * 8}
        self.jobj, self.cobj = bytes(315), bytes(0x400)
        gads, got = DATA + VARS['ifcOptions_gads'], []
        for side, entry, obj, regs in (('july', CODE + 0x5e5bc, OPT, (0, gads)), ('cxx', program.names['__ZN10IFCOptionsC1EP8MyGadget'], COBJ, (gads,))):
            self.seed(side, program, zero)
            _, err = self.call(entry, obj, regs)
            need(not err, ('constructor', side, err))
            got.append(self.state())
            if self.july:
                self.jobj = self.rd(OPT, 315)
            else:
                self.cobj = self.rd(COBJ, 0x400)
        return [k for k in got[0] if got[0][k] != got[1][k]]

    def compare(self, program, case):
        res = []
        for side in ('july', 'cxx'):
            self.seed(side, program, case)
            m = case['method']
            trace, err = self.call(CODE + MENU[m][0], OPT) if side == 'july' else self.call(program.names[ENTRY[m]], COBJ)
            res.append((err, trace, self.state()))
        (je, jt, js), (ce, ct, cs) = res
        need(not je, ('the original did not finish', case['method'], je))
        if ce:
            return 'C++ side: ' + ce
        if jt != ct:
            k = next((i for i, (a, b) in enumerate(zip(jt, ct)) if a != b), min(len(jt), len(ct)))
            return 'call %d: July %s, C++ %s' % (k, jt[k:k + 1], ct[k:k + 1])
        for k in js:
            if js[k] != cs[k]:
                if isinstance(js[k], bytes) and len(js[k]) > 300:
                    at = next(i for i in range(len(js[k])) if js[k][i] != cs[k][i])
                    return '%s differs at %x: July %s, C++ %s' % (k, at, js[k][at:at + 4].hex(), cs[k][at:at + 4].hex())
                return '%s: July %r, C++ %r' % (k, js[k], cs[k])
        self.calls.update(t[0] for t in jt)
        return None

    # ---- cases
    def make(self, n):
        r = random.Random(0x0701 + n)
        data = bytearray(self.data0)

        def put(name, off, fmt, *v):
            struct.pack_into('<' + fmt, data, VARS[name] + off, *v)

        for name, size in (('colour_lookup', 256), ('font_info', 0xe0), ('control', 0x34), ('config', 0x40), ('lbDisplay', 0x70), ('runFlags', 4), ('MyGDelay', 1), ('fullUpdate', 1),
                           ('_ZN7IFCBase14fullCopyToVRAME', 1), ('_ZN7IFCBase5gadIDE', 2), ('MyGadgets', 4), ('localPlayer', 1)):
            data[VARS[name]:VARS[name] + size] = r.randbytes(size)
        data[VARS['bio']:VARS['bio'] + 64] = r.randbytes(64)
        data[VARS['strings']:VARS['strings'] + 4 * 300] = r.randbytes(1200)
        put('b_screen', 0, 'I', S['bscreen'])
        put('scratch', 0, 'I', S['scratch'])
        put('lbDisplay', 4, 'I', S['wscreen'])
        put('font_info', 0x8c, 'I', S['space'])
        put('mouseDebug', 0, 'I', r.choice((0, 0, 1, 0x100)))
        where = [DATA + VARS[k] for k in ('ifcTitle', 'ifcPls', 'ifcLoseLevel')]
        put('_ZN7IFCBase7pullOutE', 0, 'I', r.choice(where))
        put('_ZN7IFCBase6plugInE', 0, 'I', r.choice(where))
        if r.random() < .5:  # other button positions, to show the code reads them from the table
            for g in range(10):
                put('ifcOptions_gads', 40 * g + 4, 'hhhh', *(r.randrange(-50, 700) for _ in range(4)))
        put('MyGY', 0, 'h', r.randrange(0, 480))
        put('lbDisplay', 0x50, 'i', r.choice((r.randrange(0, 640), 169 + r.randrange(-3, 120), 338 + r.randrange(-3, 120))))
        heap = bytearray(HEAPSIZE)
        heap[:0x8000] = r.randbytes(0x8000)
        struct.pack_into('<I', heap, 2, S['sprites'])
        heap[0x10000:0x10000 + SCREEN] = r.randbytes(4096) * (SCREEN // 4096)
        method = ('Update', 'Draw', 'Update', 'PlugIn', 'Update', 'PullOut')[n % 6]
        used = bytes(r.choice((0, 1)) for _ in range(8))
        names = b''.join((b'' if r.random() < .3 else bytes(r.choice(b'abcXYZ 019') for _ in range(r.randrange(1, 16)))).ljust(32, b'\0') for _ in range(8))
        typing = r.random() < (.3 if method == 'Update' else .5)
        slot = r.randrange(8)
        fields = {'selectedSlot': bytes([slot]), 'anb': struct.pack('<I', S['anb']), 'previousIFC': struct.pack('<I', r.choice(where)), 'gad': struct.pack('<I', DATA + VARS['ifcOptions_gads']),
                  'spr': struct.pack('<I', S['spr']), 'sprites': struct.pack('<I', S['sprites']), 'slotUsed': used, 'slotNames': names, 'mMs': r.randbytes(5),
                  'saveTextEntrySlot': bytes([slot if typing and r.random() < .8 else r.randrange(8) if typing else 0xff]), 'savePausedState': bytes([r.choice((0, 1))]),
                  'paletteSetMode': bytes([r.randrange(3)]), 'paletteSet': bytes([r.randrange(2)]), 'palette': r.randbytes(4)}
        returns = {'SoundManager::IsCDPlaying': r.randrange(2), 'Config::IsCurrentDriveCDROM': r.randrange(2), 'ScreenLockHandler::NestLock': r.choice((1, 1, 1, 0, -1)), 'InitMyAnimBank': S['spr'],
                   'FontStringWidth': r.randrange(150), 'GetSoundActive_': r.randrange(2), 'GetCDVolume_': r.randrange(256), 'GetCurrentSoundMasterVolume_': r.randrange(128),
                   'CheckMyGadgetsOnly': r.choice((*range(10), *range(10), -1, 10, 0x7fff)), 'TextEntry::PressedReturn': r.randrange(2), 'TextEntry::PressedEscape': r.randrange(2)}
        return {'n': n, 'method': method, 'data': bytes(data), 'heap': bytes(heap), 'fields': fields, 'returns': returns, 'files': [r.randrange(2) for _ in range(8)]}


PROBE = '''#include "ifcoptions.hpp"
#include "data.hpp"
#include "misc.hpp"
#include <cstddef>
extern "C" int layout[] = { %s };
struct Peek : public IFCBase { };
extern "C" MyGadget table[] = {%s};
'''


def layout_probe():
    """Field offsets of upstream's class, and its button table as bytes, both as the compiler lays them out."""
    text = (UP / 'bio/src/data.cpp').read_text()
    rows = text[text.index('MyGadget ifcOptions_gads[] = {') + len('MyGadget ifcOptions_gads[] = {'):]
    rows = rows[:rows.index('};')]
    order = list(FIELDS)
    src = OUT / 'probe.cpp'
    src.write_text(PROBE % (', '.join('(int)offsetof(IFCOptions, %s)' % f for f in order), rows))
    data = compile_(src, OUT / 'probe.o')
    secs, syms = coff(data)
    at = {s[0]: s for s in syms.values()}
    grab = lambda n, size: secs[at[n][2] - 1][1][at[n][1]:at[n][1] + size]
    got = dict(zip(order, struct.unpack('<%di' % len(order), grab('_layout', 4 * len(order)))))
    got['canPause'] = got['palette'] + 4
    return got, grab('_table', 440)


def sweep(args):
    """Worker: a slice of the cases on an own emulator."""
    objects, lo, hi, stop = args
    b = Bench()  # a fresh emulator: a reused one can keep translated code of the previous program
    b.layout = LAYOUT
    p = Program(objects, b.stubs)
    need(p.menu_unresolved <= {'___cxa_pure_virtual'}, p.menu_unresolved)  # bioeng.cpp's other functions never run
    b.construct(p)
    b.seen, b.calls = set(), Counter()
    bad, methods = [], Counter()
    for n in range(lo, hi):
        c = b.make(n)
        why = b.compare(p, c)
        methods[c['method'] + (' button %d' % c['returns']['CheckMyGadgetsOnly'] if c['method'] == 'Update' and c['fields']['saveTextEntrySlot'] == b'\xff' else ' typing' if c['method'] == 'Update' else '')] += 1
        if why:
            bad.append((n, c['method'], why))
            if stop:
                break
    return bad, methods, {a for a in b.seen if a < CXX}, b.calls


LAYOUT = None


def start(layout, exe):
    global LAYOUT, EXE
    LAYOUT, EXE = layout, exe


def main(argv=None):
    global EXE, OUT
    ap = argparse.ArgumentParser(description='Compare the reconstructed options menu with the July 1996 beta.')
    ap.add_argument('exe', help='gw-genewars-beta2-jul_1996.exe from genewars-re-helpers/bin')
    ap.add_argument('--cases', type=int, default=3000)
    ap.add_argument('--no-faults', action='store_true', help='skip the runs with mistakes planted in the C++')
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(errors='replace')  # some compared bytes have no character on every console
    EXE = os.path.abspath(a.exe)
    with tempfile.TemporaryDirectory() as folder:  # nothing is written into the checkout
        OUT = Path(folder)
        return compare_all(a)


def compare_all(a):
    from concurrent.futures import ProcessPoolExecutor
    source = (UP / 'bio/src/ifcoptions.cpp').read_text()
    jobs = {'': source}
    if not a.no_faults:
        for name, (old, new) in FAULTS.items():
            need(source.count(old) == 1, ('fault text', name, source.count(old)))
            jobs[name] = source.replace(old, new)

    def build(item):
        k, (name, text) = item
        src = OUT / ('opt_%d.cpp' % k)
        src.write_text(text)
        return name, compile_(src, OUT / ('opt_%d.o' % k))

    with ThreadPoolExecutor(4) as pool:
        rest = pool.submit(compile_, UP / 'bio/src/bioeng.cpp', OUT / 'opt_bioeng.o')
        probe = pool.submit(layout_probe)
        built = dict(pool.map(build, enumerate(jobs.items())))
        bioeng, (layout, table) = rest.result(), probe.result()
    b = Bench()
    b.layout = layout
    p = Program([built[''], bioeng], b.stubs)
    ctor = b.construct(p)
    gads = b.data0[VARS['ifcOptions_gads']:VARS['ifcOptions_gads'] + 440]
    with ProcessPoolExecutor(4, initializer=start, initargs=(layout, EXE)) as pool:
        step = (a.cases + 7) // 8
        runs = list(pool.map(sweep, [([built[''], bioeng], lo, min(a.cases, lo + step), False) for lo in range(0, a.cases, step)]))
        faults = dict(zip([n for n in built if n], pool.map(sweep, [([o, bioeng], 0, 600, True) for n, o in built.items() if n])))
    bad = [x for r in runs for x in r[0]]
    methods, calls = sum((r[1] for r in runs), Counter()), sum((r[3] for r in runs), Counter())
    seen = {x - CODE for r in runs for x in r[2]}
    missed = {}
    for name, (lo, hi) in MENU.items():
        spans = [(lo, TABLE[0]), (TABLE[1], hi)] if name == 'Update' else [(lo, hi)]
        ins = [i for s, e in spans for i in decoder().disasm(b.data_code(s, e), s)]
        missed[name] = (len(ins), ['%x %s %s' % (i.address, i.mnemonic, i.op_str) for i in ins if i.address not in seen])
    print('constructor differences:', ctor, '| button table bytes equal:', table == gads)
    print('cases', sum(methods.values()), 'differences', len(bad))
    for x in bad[:8]:
        print('  ', x)
    print('coverage of the original instructions:', {k: '%d of %d' % (n - len(m), n) for k, (n, m) in missed.items()})
    print('  not executed:', [x for _, m in missed.values() for x in m][:12])
    print('called functions reached: %d of %d' % (len(calls), len(CALLS)), sorted(set(CALLS) - set(calls)))
    print('per path:', dict(sorted(methods.items())))
    for n, r in faults.items():
        print('planted mistake: %-26s %s' % (n, 'CAUGHT case %d: %s' % (r[0][0][0], r[0][0][2][:110]) if r[0] else 'MISSED'))
    ok = not ctor and table == gads and not bad and all(r[0] for r in faults.values())
    print(json.dumps({'result': 'PASS' if ok else 'FAIL', 'cases': sum(methods.values()), 'faults_caught': sum(bool(r[0]) for r in faults.values()), 'faults': len(faults),
                      'source_sha256': hashlib.sha256(source.encode()).hexdigest()}))
    return 0 if ok else 1


Bench.data_code = lambda self, s, e: self.objs[1][1][s:e]

if __name__ == '__main__':
    sys.exit(main())
