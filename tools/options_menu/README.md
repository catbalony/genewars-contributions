# Options menu check

`compare.py` compares `bio/src/ifcoptions.cpp` with the machine code of the July 1996 beta. It is not part of the game build, and this folder can be deleted without affecting anything else.

You need 64-bit Python 3 and `bin/gw-genewars-beta2-jul_1996.exe` from genewars-re-helpers. The packages bring their own C++ compiler, so Watcom, MinGW and DOSBox are not needed.

From the root of this repository:

```sh
python -m pip install -r tools/options_menu/requirements.txt
python tools/options_menu/compare.py PATH/TO/gw-genewars-beta2-jul_1996.exe
```

A run takes about a minute and ends with a line containing `"result": "PASS"`. The exit code is 0 for PASS and 1 for FAIL. Nothing is written into the checkout.

## What it does

The original code and the compiled C++ run in one CPU emulator, starting from the same 3,000 made-up menu states. Every function outside the menu is replaced, on both sides, by the same recorder. After each case the script compares:

- the calls, in order, with their arguments
- all game data, the scratch buffer and the screen buffers
- every field of the menu object

It also compares the constructor and the button table, and lists any original instruction that never ran. Finally it plants 16 mistakes in copies of the C++, one at a time, and checks that each is noticed.

To see it fail, change a number in `ifcoptions.cpp` and run it again with `--no-faults`. If you change the text of a line that a planted mistake uses, the full run stops and names it.

## What it does not show

- The functions the menu calls (drawing, sound, saving, loading) are replaced, so they are not tested.
- `memcpy`, `strcpy` and `sprintf` are modelled in Python.
- `/` and `\` in paths count as equal. The original uses `\`.
- The script's list of argument types is used for both sides, so a mistake there could hide a difference.
- The C++ is compiled with clang, using packed structures and one-byte enums. It does not show that Watcom would produce the original bytes.
