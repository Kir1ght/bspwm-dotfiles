# Whisper dictation on X11

From the repository root:

```bash
sudo pacman -S --needed uv ffmpeg xclip xdotool xorg-xprop libnotify
./bin/whisper-setup
# Or, without CUDA wheels and the GPU model:
# ./bin/whisper-setup --cpu-only
```

Setup uses a user-local Python 3.12 venv and model cache in
`${XDG_DATA_HOME:-$HOME/.local/share}/whisper`. The CUDA setup downloads
CUDA 12/cuDNN 9 wheels and two CTranslate2 models (several GB). The installed
NVIDIA driver must support CUDA 12; the system CUDA toolkit need not match
the wheels. Old `ggml-*.bin` files are not used or removed. At dictation
time the engine is offline, and a GPU error or timeout retries with CPU INT8.
GPU dictation uses full `large-v3`; both modes default to Russian rather than
redetecting the language mid-recording. For an English-only recording use
`whisper-type --gpu --language en`; for mixed-language detection use
`whisper-type --gpu --language auto`. A CPU fallback keeps the chosen language.
Recording audio is temporary. Old lecture files are untouched.

The repo's installer installs the new `sxhkd` bindings. For a targeted
migration instead, back up `~/bin/whisper-type` and your `sxhkdrc`, install
`bin/whisper-type` with mode `0755` in `~/bin`, copy **only** the two Whisper
bindings from `config/sxhkd/sxhkdrc` into your local `sxhkdrc`, and reload
`sxhkd` (its `SIGUSR1`). No other hotkeys need changing.

## Check the two modes

```bash
./bin/whisper-type --check-gpu
# Expected after setup: CUDA devices: 1; float16 OK
```

In a blank editor, press `Super+D`, speak, then press it again. Expect a
short `Recording…` marker when the dictation starts and a `Done` marker once
the text is pasted; errors and the CPU-fallback notice are shown in English.
To exercise the CPU fallback on purpose, run
`CUDA_VISIBLE_DEVICES='' ./bin/whisper-type --gpu` and stop that recording
with a second invocation. It should announce the fallback rather than stall.

On the laptop in this repo, test the CPU path with the GPU already suspended:

```bash
watch -n 0.5 cat /sys/bus/pci/devices/0000:01:00.0/power/runtime_status
```

Keep that output visible, focus a blank editor, use `Super+Shift+D`, speak,
and press the same shortcut again. Expect the text to appear with
`suspended` throughout if no other process is using the GPU. Do not run
`nvidia-smi` or `--check-gpu` during this test: both can wake the GPU.

## Check the paste without recording

Run the following, focus a blank editor in the next three seconds, and
check that the string arrives verbatim. Repeat once in US and once in RU;
repeat in an empty Alacritty input to exercise `Ctrl+Shift+V`.

```bash
(sleep 3; printf '%s' 'Ёжик — Hello! №42 «кавычки» @#$%^&*()[]{} / \ +-= 🐧' |
  ./bin/whisper-type --cpu --paste-text --restore-clipboard)
```

If an app has a custom shortcut, use `--paste terminal`, `--paste insert`,
or `--paste clipboard` for a manual paste. The hotkeys restore previous
plain text on a best-effort basis; if the previous clipboard isn't plain text,
or the focus changed, the transcript stays available for manual paste.
