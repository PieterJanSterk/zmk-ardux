# zmk-ardux (Pieter-Jan's Paintbrush)

Personal ZMK config for a custom 8-key chorded keyboard (the "Paintbrush",
ARDUX layout). Forked from arduxio/zmk-ardux (remote `upstream`).
Only the Paintbrush on a nice!nano v2 is used; other ARDUX boards were removed.

## Hardware and build
- Board: `nice_nano_v2`. Shields: `the_paintbrush_left`, `the_paintbrush_right`.
- ZMK is pinned to `v0.3` in `config/west.yml`.
- Firmware is built by GitHub Actions (`.github/workflows/build.yml`), not locally.
  What gets built is listed in `build.yaml` in the repo root. Flash the `.uf2`
  from the build artifacts. There is no way to test on the keyboard from here.
- `build.yaml` has temporary DEBUG entries (`zmk-usb-logging` snippet, verbose
  logs). Never set `CONFIG_ZMK_USB_LOGGING=y` in a `.conf`: with the nice!nano it
  breaks the Kconfig step. Use the snippet instead.

## Layout of the Paintbrush shield (`config/boards/shields/the_paintbrush/`)
- `the_paintbrush_layers.dtsi`: the layers, shared by BOTH halves. Rows are
  written once in left-hand order with `ARDUX_ROW(a,b,c,d)`.
- `the_paintbrush_left.keymap` / `the_paintbrush_right.keymap`: only define the
  matrix positions (`KEY_*`) and `ARDUX_ROW` (left keeps the order, right reverses
  it), then include `ardux.dtsi` and the layers. Edit layers in ONE place.
- `ardux.dtsi` (in this folder): Belgian ARDUX combos, hold-taps and macros for
  both halves.
- `keys_fr_belgian.h`: `FR_*` keycodes. Letters are sent as the HID usage a
  Belgian AZERTY host expects, so the host (or Draftling) must be on AZERTY.
- Position order: left S T R A / O I Y E, right A R T S / E Y I O. Both halves
  wire the same pin to the same letter; the right overlay only numbers the
  positions in reverse.
- `config/ardux.dtsi` is the stock upstream ARDUX file and is no longer used by
  the Paintbrush.

## Conventions
- Comment all keymap and config changes so they stay maintainable.
- Work test-as-you-go: one small change per commit, then build, flash, test.
- Do not commit large untested blocks. Prefer a separate test layer over editing
  the real layers.
- Commit on a branch, never directly on `main`.

## Working on Windows
- The working copy has CRLF line endings, the repo stores LF. Git therefore shows
  most files as modified. Do not commit line-ending-only changes. To stage a small
  edit to an existing file, apply it to the blob from `git show HEAD:<path>`.

## Known issues and open questions
- OLED (SSD1306 128x32 on I2C, address 0x3c) stays dark; driver writes frames
  without errors, so overlay settings or power are suspected.
- The Bluetooth name still shows "The Paintbrush" although config says
  "PJs Keyboard". Try flashing the `settings_reset` image.
- Draftling (writerdeck firmware on ESP32-S3, BLE-only keyboards) shows no input
  from this keyboard. Open test: build with `CONFIG_ZMK_POINTING=n` and
  `&out OUT_BLE` (layer 5, S key) while pairing.
- `BT_SEL 5` on layer 5: ZMK may only have 5 profiles (0-4). Not verified.
