# Avatar of Amaredon

A very small VTuber app for the Mac. Each avatar is two looping videos: one for when you're **silent** and one for when you're **speaking**. While your voice is louder than the threshold, the speaking video shows; otherwise the silent one.

- Each avatar has its own **tab**; switch between them with the tabs or the keys **1–9**.
- Choose your **voice input** (any microphone or audio interface, including virtual devices such as BlackHole or Loopback) and, on interfaces with several inputs, one **channel**.
- Set the **threshold** on a live level meter, and a **hold** time so the avatar doesn't flicker between words.
- Switching is **frame-exact**: the new video continues at exactly the frame that was showing, forever, without drifting.
- **OBS mode** shrinks the window to its smallest size and shows nothing but the avatar, ready to capture in OBS. **Fullscreen** and **Hide UI** keep a slim top bar.

Everything is one Python file, `avatar_of_amaredon.py`. You don't compile anything yourself: the installer builds a tiny native launcher automatically, using Apple's command-line tools (which Homebrew installs). macOS needs that launcher before it lets the app use the microphone.

![Avatar of Amaredon with the Covenant theme: the voice input bar with the level meter above the threshold, and a pigeon avatar on a green screen, speaking](screenshot.png)

---

## Requirements

- **macOS**
- **Python 3.9 or newer.** To check, open Terminal and run:

  ```
  python3 --version
  ```

  If Python is missing, macOS offers to install it. You can also install it from [python.org](https://www.python.org/downloads/macos/) or with Homebrew (`brew install python`).
- **ffmpeg** combines each avatar's two videos (see below). If you have it from Homebrew (`brew install ffmpeg`), the app uses that; if not, the installer downloads a copy just for the app.
- **An internet connection for the first install.**

---

## Install

1. Download `avatar_of_amaredon.py`, or clone this repository.
2. Open **Terminal** and run:

   ```
   python3 [path to avatar_of_amaredon.py] --install
   ```

   Replace `[path to avatar_of_amaredon.py]` with where the file is on your Mac. The easiest way is to type `python3 `, drag the file onto the Terminal window to fill in its path, and then type ` --install`.
3. Wait about a minute while it sets up. When it's done, **Avatar of Amaredon** opens on its own.
4. The first time it listens, macOS asks whether Avatar of Amaredon may use the microphone. Click **Allow**.

The app is installed in the **Applications** folder inside your home folder (`~/Applications`). From now on you can start it from Spotlight, Launchpad or Finder, and drag it to your Dock to keep it there.

---

## Using it

1. Click **Add an avatar** (or **+** in the tab bar) and give it a name.
2. Choose its **silent video** and **speaking video**. They work best when both have the same size and length and loop seamlessly.
3. In the **Voice input** bar, choose your microphone (and, for audio interfaces, a channel or "All channels").
4. Speak, and drag the **threshold** slider so that the level meter crosses the line when you talk but not when you're quiet. The meter turns to the accent color above the threshold, and the indicator in the top bar says **Speaking**.
5. Adjust **Hold** (how long the speaking video stays after you stop, 250 ms by default) until the mouth doesn't flicker between words.
6. Pick a **background** color. A green or blue screen is easy to remove in OBS with a *Chroma Key* filter.

### OBS mode, fullscreen and hiding the controls

| | |
|---|---|
| **OBS mode** button or **O** | Shrinks the window to its smallest size (700×450, as if you dragged its corner all the way in) and hides everything except the avatar, including the top bar. Leave with **O**, **Esc**, or a double-click on the avatar; the window returns to the size it had. |
| **Fullscreen** button or **F** | Fullscreen, showing only the avatar and the slim top bar. |
| **Hide UI** / **Show UI** button or **H** | Hides or shows the controls, in or out of fullscreen. |
| **Esc** | Leaves OBS mode or fullscreen. |
| **1–9** | Switches to avatar 1–9. |

### Showing it on stream

Switch on **OBS mode** (**O**). In OBS, add a **macOS Screen Capture** source set to *Window Capture* of Avatar of Amaredon, and add a **Chroma Key** filter for the background color you chose. If the capture includes the window's title bar, crop it off with the source's *Crop* (or **Alt**-drag). In a browser tab, OBS mode only hides the controls, because websites can't resize the browser window.

---

## How the frame-exact switching works

The first time you use an avatar, the app makes one **combined video** with ffmpeg: the silent video on top, the speaking video below. The window plays that single video and shows only its top or its bottom half. Because both halves come from the same frame of the same video, a switch always continues at exactly the frame that was showing, and the two can never drift apart.

- Making the combined video takes a moment (a few seconds for a short loop). Meanwhile the avatar already plays, with a small progress note in the corner; until it's done, switching is close but not guaranteed frame-exact.
- Combined videos are kept in `~/Library/Caches/Avatar of Amaredon/combined-avatars`, so the next launch starts instantly. They are remade automatically when you change either video, and removed when no avatar uses them anymore.
- If the two videos have **different lengths**, the shorter one loops until the longer one ends. If they have **different sizes**, the speaking video is fitted inside the silent video's size, with black bars.
- Any video format ffmpeg can read works, including `.mkv`. Large avatars (1440p and up) are combined as H.265, which Macs play in hardware.
- The videos are always played **without sound**; the sound on your stream is your microphone.

### If a video goes missing

If one of an avatar's videos is moved, renamed or deleted, or its drive is disconnected, the avatar shows **video missing** with the path it expected, and its tab gets a red **!**. Reconnect the drive or put the file back and return to the app's window (it picks the video up again by itself), or click **Locate…** to point it at the new place.

---

## Updating to a new version

1. Click **Quit** in the app (or press Cmd+Q).
2. Run the install command again with the new file:

   ```
   python3 [path to avatar_of_amaredon.py] --install
   ```

Your avatars, voice settings and theme are kept.

---

## Where things are stored

| What | Where |
|---|---|
| The app | `~/Applications/Avatar of Amaredon.app` |
| Your settings (avatars, voice, theme) | `~/Library/Application Support/Avatar of Amaredon/configuration.json` |
| The app's private Python environment | `~/Library/Application Support/Avatar of Amaredon/python-environment` |
| Combined avatar videos | `~/Library/Caches/Avatar of Amaredon/combined-avatars` |
| Log file (useful when something goes wrong) | `~/Library/Logs/Avatar of Amaredon.log` |

---

## Uninstall

Delete these and the app is gone completely:

- `~/Applications/Avatar of Amaredon.app`
- `~/Library/Application Support/Avatar of Amaredon`
- `~/Library/Caches/Avatar of Amaredon`
- `~/Library/Logs/Avatar of Amaredon.log`

To also remove the microphone permission: System Settings → Privacy & Security → Microphone.

---

## Troubleshooting

**The level meter doesn't move.**
Almost always this is the microphone permission: without it, macOS still opens the input but sends only silence, and the app then shows a message with an **Open Microphone Settings** button. In System Settings → Privacy & Security → **Microphone**, switch on **Avatar of Amaredon** (it may be listed as **Python**), then quit and reopen the app.

If the app isn't in that list at all, macOS never asked. Make it ask again: quit the app, run this in Terminal, and reopen the app:

```
tccutil reset Microphone local.avatarofamaredon.app
```

**My audio interface or virtual device isn't in the list.**
Click **Refresh** next to the input list after plugging it in.

**The avatar flickers while I talk.**
Raise **Hold**, or lower the threshold a little.

**"Making the frame-exact version" never finishes, or says it failed.**
Check the log file at `~/Library/Logs/Avatar of Amaredon.log`. Without ffmpeg (`brew install ffmpeg`, or run the installer again) avatars still work, but switching is only close to, not exactly, frame-exact.

**The app doesn't open, or closes right away.**
Check the log file. Running the install command again usually fixes a broken setup.

---

## Command-line options

You don't need these for normal use.

```
python3 avatar_of_amaredon.py --install                 Install the app and open it
python3 avatar_of_amaredon.py --install --no-open       Install without opening
python3 avatar_of_amaredon.py --install-directory /Applications
                                                        Install somewhere other than ~/Applications
python3 avatar_of_amaredon.py                           Run without installing
python3 avatar_of_amaredon.py --browser                 Run in a browser tab instead of the app's own window
```
