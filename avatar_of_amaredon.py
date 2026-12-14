#!/usr/bin/env python3
"""
Avatar of Amaredon
==================

A very small VTuber app. Each tab is an avatar made of two looping videos: a silent one and a speaking one.
While your voice is louder than the threshold, the speaking video shows; otherwise the silent one.
The two videos are combined into one (silent on top, speaking below) and only one half is shown,
so a switch always continues at exactly the frame that was showing: they can never drift apart.

* Choose the voice input (any input device macOS knows, including virtual ones) and, optionally, one channel of it.
* Set the volume threshold on the live level meter, and how long to hold the speaking video after you stop.
* Fullscreen hides everything except the avatar and a slim top bar (which can show the controls again).

The installer adds pywebview (for the app's own window) and sounddevice (to read the voice input), and,
when Homebrew's ffmpeg is not installed, a copy of ffmpeg (used to combine the two videos).

Usage
-----
    python3 avatar_of_amaredon.py --install   Create "Avatar of Amaredon.app" in ~/Applications and open it
    python3 avatar_of_amaredon.py             Run directly (own window if pywebview is installed, else browser)
    python3 avatar_of_amaredon.py --browser   Run directly in a browser tab

Settings are stored in:
    ~/Library/Application Support/Avatar of Amaredon/configuration.json
"""

import argparse
import array
import collections
import json
import math
import os
import plistlib
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APPLICATION_NAME = "Avatar of Amaredon"
APPLICATION_BUNDLE_IDENTIFIER = "local.avatarofamaredon.app"
APPLICATION_VERSION = "1.0"

APPLICATION_SUPPORT_DIRECTORY = Path.home() / "Library" / "Application Support" / APPLICATION_NAME
CONFIGURATION_FILE_PATH = APPLICATION_SUPPORT_DIRECTORY / "configuration.json"
RUNNING_INSTANCE_FILE_PATH = APPLICATION_SUPPORT_DIRECTORY / "running-instance.json"
LOG_FILE_PATH = Path.home() / "Library" / "Logs" / f"{APPLICATION_NAME}.log"
PYTHON_ENVIRONMENT_DIRECTORY = APPLICATION_SUPPORT_DIRECTORY / "python-environment"
# Combined avatar videos (silent on top, speaking below), kept between launches.
COMBINED_VIDEOS_DIRECTORY = Path.home() / "Library" / "Caches" / APPLICATION_NAME / "combined-avatars"

# Objects of Amaredon uses 47321 and Clipper of Amaredon 47322.
PREFERRED_PORT_NUMBER = 47323
IDLE_SHUTDOWN_SECONDS = 60 * 60
WELL_KNOWN_TOOL_DIRECTORIES = ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin", "/usr/bin"]

MEDIA_CHUNK_SIZE = 512 * 1024
MEDIA_CONTENT_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".webm": "video/webm", ".avi": "video/x-msvideo",
}
VIDEO_SLOTS = ("silent", "speaking")

# Voice level: how often the window gets a new level, and the quietest level shown.
LEVEL_UPDATES_PER_SECOND = 60
SILENCE_DECIBELS = -100.0
DEFAULT_THRESHOLD_DECIBELS = -35.0
DEFAULT_HOLD_MILLISECONDS = 250
DEFAULT_BACKGROUND_COLOR = "#00ff00"
# The window's smallest size; OBS mode shrinks the window to exactly this.
MINIMUM_WINDOW_SIZE = (700, 450)


# --------------------------------------------------------------------------------------------
# Shared parts (the same as in Clipper of Amaredon): ffmpeg, video information, dialogs, files, window
# --------------------------------------------------------------------------------------------

def find_tool(tool_name):
    found_path = shutil.which(tool_name)
    if found_path:
        return found_path
    for tool_directory in WELL_KNOWN_TOOL_DIRECTORIES:
        candidate_path = os.path.join(tool_directory, tool_name)
        if os.path.isfile(candidate_path) and os.access(candidate_path, os.X_OK):
            return candidate_path
    return None


def find_bundled_ffmpeg():
    """The copy of ffmpeg that the installer adds when Homebrew's ffmpeg is missing (imageio-ffmpeg)."""
    try:
        import imageio_ffmpeg
        bundled_path = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled_path and os.path.isfile(bundled_path):
            return bundled_path
    except Exception:
        return None
    return None


def find_video_tools():
    """
    Returns {"ffmpeg": path or None, "ffprobe": path or None, "source": description}.
    ffprobe is optional: without it, video information is read from ffmpeg's own output.
    """
    ffmpeg_path = find_tool("ffmpeg")
    ffprobe_path = find_tool("ffprobe")
    if ffmpeg_path:
        source_description = "Homebrew" if ffmpeg_path.startswith(("/opt/homebrew", "/usr/local")) else ffmpeg_path
        return {"ffmpeg": ffmpeg_path, "ffprobe": ffprobe_path, "source": source_description}
    bundled_ffmpeg_path = find_bundled_ffmpeg()
    if bundled_ffmpeg_path:
        return {"ffmpeg": bundled_ffmpeg_path, "ffprobe": None, "source": "built-in copy"}
    return {"ffmpeg": None, "ffprobe": None, "source": None}


def parse_frame_rate(frame_rate_text):
    """Turns "60000/1001" or "59.94" into 59.94. Returns None when unknown."""
    if not frame_rate_text:
        return None
    try:
        if "/" in str(frame_rate_text):
            numerator_text, denominator_text = str(frame_rate_text).split("/", 1)
            denominator = float(denominator_text)
            if denominator == 0:
                return None
            frame_rate = float(numerator_text) / denominator
        else:
            frame_rate = float(frame_rate_text)
    except ValueError:
        return None
    return frame_rate if frame_rate > 0 else None


def friendly_read_error(error_text):
    if "Invalid data found" in error_text or "could not find codec" in error_text.lower():
        return "This file is not a video that ffmpeg can read."
    last_line = error_text.strip().splitlines()[-1] if error_text.strip() else ""
    return last_line or "ffmpeg could not read this file."


def build_video_information(video_path, duration_seconds, width, height, frame_rate, video_codec, has_audio, audio_codec):
    if not duration_seconds or duration_seconds <= 0:
        raise VideoToolError("Could not read the length of this video.")
    if not width or not height:
        raise VideoToolError("This file has no video picture that ffmpeg can read.")
    file_name = os.path.basename(video_path)
    return {
        "path": video_path,
        "fileName": file_name,
        "directory": os.path.dirname(video_path),
        "stem": os.path.splitext(file_name)[0] or file_name,
        "duration": round(float(duration_seconds), 6),
        "width": int(width),
        "height": int(height),
        "frameRate": round(frame_rate, 3) if frame_rate else None,
        "videoCodec": video_codec or "",
        "hasAudio": bool(has_audio),
        "audioCodec": audio_codec or "",
        "sizeBytes": os.path.getsize(video_path),
        "modifiedTime": os.path.getmtime(video_path),
    }


def read_video_information_with_ffprobe(ffprobe_path, video_path):
    completed_process = subprocess.run(
        [ffprobe_path, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", video_path],
        capture_output=True, text=True,
    )
    if completed_process.returncode != 0:
        raise VideoToolError(friendly_read_error(completed_process.stderr))
    probe_result = json.loads(completed_process.stdout or "{}")
    streams = probe_result.get("streams", [])
    video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"
                         and not stream.get("disposition", {}).get("attached_pic")), None)
    audio_stream = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video_stream is None:
        raise VideoToolError("This file has no video picture.")

    width, height = video_stream.get("width"), video_stream.get("height")
    rotation_degrees = 0
    for side_data in video_stream.get("side_data_list", []) or []:
        if "rotation" in side_data:
            rotation_degrees = int(float(side_data["rotation"]))
    if not rotation_degrees and video_stream.get("tags", {}).get("rotate"):
        rotation_degrees = int(float(video_stream["tags"]["rotate"]))
    if abs(rotation_degrees) % 180 == 90:
        width, height = height, width

    duration_seconds = None
    for duration_text in (probe_result.get("format", {}).get("duration"), video_stream.get("duration")):
        try:
            duration_seconds = float(duration_text)
            break
        except (TypeError, ValueError):
            continue
    frame_rate = parse_frame_rate(video_stream.get("avg_frame_rate")) or parse_frame_rate(video_stream.get("r_frame_rate"))
    return build_video_information(
        video_path, duration_seconds, width, height, frame_rate,
        video_stream.get("codec_name"), audio_stream is not None, audio_stream.get("codec_name") if audio_stream else None,
    )


def read_video_information_with_ffmpeg(ffmpeg_path, video_path):
    """Fallback when ffprobe is missing: read the summary ffmpeg prints about its input."""
    completed_process = subprocess.run([ffmpeg_path, "-hide_banner", "-i", video_path], capture_output=True, text=True)
    summary_text = completed_process.stderr
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", summary_text)
    if not duration_match:
        raise VideoToolError(friendly_read_error(summary_text))
    duration_seconds = int(duration_match.group(1)) * 3600 + int(duration_match.group(2)) * 60 + float(duration_match.group(3))

    video_line = next((line for line in summary_text.splitlines() if "Video:" in line and "attached pic" not in line), None)
    if video_line is None:
        raise VideoToolError("This file has no video picture.")
    size_match = re.search(r",\s*(\d{2,5})x(\d{2,5})", video_line)
    frame_rate_match = re.search(r"([\d.]+)\s*fps", video_line) or re.search(r"([\d.]+)\s*tbr", video_line)
    codec_match = re.search(r"Video:\s*([A-Za-z0-9_]+)", video_line)
    audio_line = next((line for line in summary_text.splitlines() if "Audio:" in line), None)
    audio_codec_match = re.search(r"Audio:\s*([A-Za-z0-9_]+)", audio_line) if audio_line else None

    width, height = (int(size_match.group(1)), int(size_match.group(2))) if size_match else (None, None)
    rotation_match = re.search(r"rotation of (-?[\d.]+) degrees", summary_text) or re.search(r"rotate\s*:\s*(-?\d+)", summary_text)
    if rotation_match and width and abs(int(float(rotation_match.group(1)))) % 180 == 90:
        width, height = height, width
    return build_video_information(
        video_path, duration_seconds, width, height,
        parse_frame_rate(frame_rate_match.group(1)) if frame_rate_match else None,
        codec_match.group(1) if codec_match else None,
        audio_line is not None, audio_codec_match.group(1) if audio_codec_match else None,
    )


def read_video_information(video_tools, video_path):
    if not video_tools["ffmpeg"]:
        raise VideoToolError("ffmpeg is not installed. Install it with: brew install ffmpeg (or run the installer again).")
    expanded_path = os.path.abspath(os.path.expanduser(video_path))
    if not os.path.isfile(expanded_path):
        raise VideoToolError(f"File not found: {video_path}")
    if video_tools["ffprobe"]:
        return read_video_information_with_ffprobe(video_tools["ffprobe"], expanded_path)
    return read_video_information_with_ffmpeg(video_tools["ffmpeg"], expanded_path)


class DialogUnavailableError(Exception):
    pass


def run_applescript(script_lines, script_arguments):
    if sys.platform != "darwin" or shutil.which("osascript") is None:
        raise DialogUnavailableError("This dialog only works on macOS. Type or paste the path instead.")
    command = ["osascript"]
    for script_line in script_lines:
        command += ["-e", script_line]
    command += script_arguments
    completed_process = subprocess.run(command, capture_output=True, text=True)
    if completed_process.returncode != 0:
        if "-128" in completed_process.stderr:
            return None
        raise DialogUnavailableError(completed_process.stderr.strip() or "The dialog failed.")
    return completed_process.stdout.strip() or None


def existing_directory_or_empty(directory_path):
    expanded_path = os.path.expanduser((directory_path or "").strip())
    return expanded_path if expanded_path and os.path.isdir(expanded_path) else ""


CHOOSE_FILE_APPLESCRIPT_LINES = [
    "on run argv",
    "activate",
    "set startPath to item 1 of argv",
    "set allowMultiple to ((item 2 of argv) is \"yes\")",
    "set promptText to item 3 of argv",
    "if startPath is not \"\" then",
    "set chosenFiles to choose file with prompt promptText default location (POSIX file startPath) multiple selections allowed allowMultiple",
    "else",
    "set chosenFiles to choose file with prompt promptText multiple selections allowed allowMultiple",
    "end if",
    "if class of chosenFiles is not list then set chosenFiles to {chosenFiles}",
    "set outputLines to {}",
    "repeat with chosenFile in chosenFiles",
    "set end of outputLines to POSIX path of chosenFile",
    "end repeat",
    "set AppleScript's text item delimiters to linefeed",
    "return outputLines as text",
    "end run",
]


def reveal_in_finder(path_to_reveal):
    expanded_path = os.path.expanduser(path_to_reveal or "")
    if not os.path.exists(expanded_path):
        raise FileNotFoundError(f"Not found: {path_to_reveal}")
    if sys.platform != "darwin":
        raise DialogUnavailableError("Showing files in Finder only works on macOS.")
    subprocess.run(["open", "-R", expanded_path], check=False)


def remove_file_quietly(file_path):
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass


def write_png_file(output_path, image_width, image_height, rgba_bytes):
    def png_chunk(chunk_type, chunk_data):
        chunk = chunk_type + chunk_data
        return struct.pack(">I", len(chunk_data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)

    row_length = image_width * 4
    raw_rows = bytearray()
    for row_index in range(image_height):
        raw_rows.append(0)
        raw_rows += rgba_bytes[row_index * row_length:(row_index + 1) * row_length]
    png_bytes = b"\x89PNG\r\n\x1a\n"
    png_bytes += png_chunk(b"IHDR", struct.pack(">IIBBBBB", image_width, image_height, 8, 6, 0, 0, 0))
    png_bytes += png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
    png_bytes += png_chunk(b"IEND", b"")
    with open(output_path, "wb") as png_file:
        png_file.write(png_bytes)


def create_icns_file(resources_directory):
    """Builds AppIcon.icns with the tools that ship with macOS (sips, iconutil). Returns True on success."""
    if shutil.which("sips") is None or shutil.which("iconutil") is None:
        return False
    with tempfile.TemporaryDirectory() as temporary_directory:
        base_png_path = os.path.join(temporary_directory, "base.png")
        draw_application_icon(base_png_path, 512)
        iconset_directory = os.path.join(temporary_directory, "AppIcon.iconset")
        os.mkdir(iconset_directory)
        for base_size in (16, 32, 128, 256):
            for multiplier, suffix in ((1, ""), (2, "@2x")):
                pixel_size = base_size * multiplier
                subprocess.run(
                    ["sips", "-z", str(pixel_size), str(pixel_size), base_png_path,
                     "--out", os.path.join(iconset_directory, f"icon_{base_size}x{base_size}{suffix}.png")],
                    capture_output=True, check=True,
                )
        shutil.copy(base_png_path, os.path.join(iconset_directory, "icon_512x512.png"))
        subprocess.run(
            ["iconutil", "-c", "icns", iconset_directory, "-o", os.path.join(resources_directory, "AppIcon.icns")],
            capture_output=True, check=True,
        )
    return True


def read_running_instance_information():
    """Returns the saved {url, token, ...} of a running copy of the app, or None if none is reachable."""
    try:
        with open(RUNNING_INSTANCE_FILE_PATH, "r", encoding="utf-8") as running_instance_file:
            instance_information = json.load(running_instance_file)
    except (OSError, ValueError):
        return None
    instance_url = instance_information.get("url")
    if not instance_url:
        return None
    try:
        with urllib.request.urlopen(instance_url + "api/ping", timeout=1.5) as ping_response:
            if json.loads(ping_response.read().decode("utf-8")).get("application") == APPLICATION_NAME:
                return instance_information
    except Exception:
        return None
    return None


def ask_running_instance_to_come_forward(instance_information):
    """Asks an already running copy to show its window. Returns True if it has one."""
    if not instance_information.get("hasNativeWindow") or not instance_information.get("token"):
        return False
    request = urllib.request.Request(
        instance_information["url"] + "api/focus", data=b"{}", method="POST",
        headers={"X-Session-Token": instance_information["token"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=2):
            return True
    except Exception:
        return False


def import_native_window_library():
    try:
        import webview
        return webview
    except Exception:
        return None


def prepare_macos_application_appearance():
    """Makes the menu bar and Dock say "Avatar of Amaredon" with the app icon instead of "Python"."""
    if sys.platform != "darwin":
        return
    try:
        from Foundation import NSBundle
        main_bundle = NSBundle.mainBundle()
        for bundle_information in (main_bundle.localizedInfoDictionary(), main_bundle.infoDictionary()):
            if bundle_information is not None:
                bundle_information["CFBundleName"] = APPLICATION_NAME
    except Exception as appearance_error:
        print(f"(Could not set the application name: {appearance_error})")
    try:
        from AppKit import NSApplication, NSImage
        icon_path = Path(__file__).resolve().parent / "AppIcon.icns"
        if icon_path.exists():
            icon_image = NSImage.alloc().initWithContentsOfFile_(str(icon_path))
            if icon_image is not None:
                NSApplication.sharedApplication().setApplicationIconImage_(icon_image)
    except Exception as appearance_error:
        print(f"(Could not set the Dock icon: {appearance_error})")


def remove_running_instance_file(server_url):
    try:
        with open(RUNNING_INSTANCE_FILE_PATH, "r", encoding="utf-8") as running_instance_file:
            if json.load(running_instance_file).get("url") == server_url:
                os.remove(RUNNING_INSTANCE_FILE_PATH)
    except (OSError, ValueError):
        pass


def load_configuration():
    try:
        with open(CONFIGURATION_FILE_PATH, "r", encoding="utf-8") as configuration_file:
            return normalize_configuration(json.load(configuration_file))
    except FileNotFoundError:
        return build_default_configuration()
    except (OSError, ValueError) as loading_error:
        print(f"Could not read the configuration, starting with defaults: {loading_error}", file=sys.stderr)
        return build_default_configuration()


def save_configuration(configuration):
    APPLICATION_SUPPORT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_path = tempfile.mkstemp(
        dir=str(APPLICATION_SUPPORT_DIRECTORY), prefix=".configuration-", suffix=".json"
    )
    with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
        json.dump(configuration, temporary_file, indent=2, ensure_ascii=False)
    os.replace(temporary_path, CONFIGURATION_FILE_PATH)


class VideoToolError(Exception):
    """A problem with ffmpeg or the video that should be shown to the user as is."""


class InputMissingError(Exception):
    """The tab's input video is no longer where it was (moved, renamed, deleted, or its drive is disconnected)."""




# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------

def build_default_configuration():
    return {
        "theme": "default",
        # Voice input, shared by all avatars.
        "voice": {
            "deviceName": "",          # empty: the Mac's default input
            "channel": 0,              # 0: all channels (the loudest counts); 1, 2, ...: just that channel
            "thresholdDecibels": DEFAULT_THRESHOLD_DECIBELS,
            "holdMilliseconds": DEFAULT_HOLD_MILLISECONDS,
        },
        "lastVideoDirectory": "",
        "tabs": [],
        "selectedTabId": "",
    }


def clamp_number(raw_value, minimum, maximum, default_value):
    try:
        number = float(raw_value)
    except (TypeError, ValueError):
        return default_value
    if math.isnan(number):
        return default_value
    return max(minimum, min(maximum, number))


def normalize_color(raw_color, default_color=DEFAULT_BACKGROUND_COLOR):
    color = str(raw_color or "").strip()
    return color.lower() if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else default_color


def normalize_tab(raw_tab):
    if not isinstance(raw_tab, dict) or not str(raw_tab.get("id", "")).strip():
        return None
    return {
        "id": str(raw_tab["id"]),
        "name": str(raw_tab.get("name", "")),
        "silentPath": str(raw_tab.get("silentPath", "")),
        "speakingPath": str(raw_tab.get("speakingPath", "")),
        "backgroundColor": normalize_color(raw_tab.get("backgroundColor")),
    }


def normalize_configuration(raw_configuration):
    configuration = build_default_configuration()
    if not isinstance(raw_configuration, dict):
        return configuration
    configuration["theme"] = str(raw_configuration.get("theme", "default")) or "default"
    raw_voice = raw_configuration.get("voice") if isinstance(raw_configuration.get("voice"), dict) else {}
    configuration["voice"] = {
        "deviceName": str(raw_voice.get("deviceName", "")),
        "channel": int(clamp_number(raw_voice.get("channel"), 0, 64, 0)),
        "thresholdDecibels": round(clamp_number(raw_voice.get("thresholdDecibels"), -90, 0, DEFAULT_THRESHOLD_DECIBELS), 1),
        "holdMilliseconds": int(clamp_number(raw_voice.get("holdMilliseconds"), 0, 3000, DEFAULT_HOLD_MILLISECONDS)),
    }
    configuration["lastVideoDirectory"] = str(raw_configuration.get("lastVideoDirectory", ""))
    seen_tab_identifiers = set()
    for raw_tab in raw_configuration.get("tabs", []) if isinstance(raw_configuration.get("tabs"), list) else []:
        tab = normalize_tab(raw_tab)
        if tab and tab["id"] not in seen_tab_identifiers:
            seen_tab_identifiers.add(tab["id"])
            configuration["tabs"].append(tab)
    selected_tab_identifier = str(raw_configuration.get("selectedTabId", ""))
    configuration["selectedTabId"] = selected_tab_identifier if selected_tab_identifier in seen_tab_identifiers else ""
    return configuration


# --------------------------------------------------------------------------------------------
# Voice input
# --------------------------------------------------------------------------------------------

def import_sounddevice():
    try:
        import sounddevice
        return sounddevice, None
    except ImportError as import_error:
        return None, f"sounddevice could not be loaded ({import_error}). Run the installer (--install) to add it."
    except OSError as library_error:
        return None, f"The audio library could not be loaded: {library_error}"


MICROPHONE_SETTINGS_ADDRESS = "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"


def microphone_permission():
    """
    Asks macOS whether this app may use the microphone: "allowed", "denied", "restricted", "not-asked",
    or "unknown" (not on macOS, or Apple's AVFoundation bridge isn't installed).
    """
    if sys.platform != "darwin":
        return "unknown"
    try:
        import AVFoundation
        status_code = AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_(AVFoundation.AVMediaTypeAudio)
    except Exception:
        return "unknown"
    return {0: "not-asked", 1: "restricted", 2: "denied", 3: "allowed"}.get(int(status_code), "unknown")


def ask_for_microphone_permission():
    """Shows macOS's "allow microphone?" popup if the app hasn't been asked yet. Returns the permission afterwards."""
    if microphone_permission() != "not-asked":
        return microphone_permission()
    try:
        import AVFoundation
        answered = threading.Event()
        AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
            AVFoundation.AVMediaTypeAudio, lambda granted: answered.set())
        answered.wait(timeout=120)
    except Exception as request_error:
        print(f"(Could not ask for microphone access: {request_error})")
    return microphone_permission()


def open_microphone_settings():
    if sys.platform == "darwin":
        subprocess.run(["open", MICROPHONE_SETTINGS_ADDRESS], check=False)


class AudioMonitor:
    """
    Reads one input device and keeps track of how loud it is, in decibels (dBFS: 0 is the loudest possible).
    The window asks for the level many times per second; it gets the loudest level since it last asked,
    so short sounds are never missed between two updates.
    """

    def __init__(self):
        self.sounddevice, self.unavailable_reason = import_sounddevice()
        self.lock = threading.Lock()
        self.stream = None
        self.device_name = ""
        self.device_channel_count = 0
        self.channel = 0
        self.current_decibels = SILENCE_DECIBELS
        self.loudest_since_read = SILENCE_DECIBELS
        self.last_audio_time = 0.0
        self.started_time = 0.0
        self.has_received_sound = False
        self.error = None

    def list_input_devices(self):
        if not self.sounddevice:
            return []
        try:
            all_devices = self.sounddevice.query_devices()
            default_input_index = self.sounddevice.default.device[0]
        except Exception as listing_error:
            self.error = f"Could not list audio inputs: {listing_error}"
            return []
        input_devices = []
        for device_index, device in enumerate(all_devices):
            if device.get("max_input_channels", 0) > 0:
                input_devices.append({
                    "name": device["name"],
                    "channels": int(device["max_input_channels"]),
                    "isDefault": device_index == default_input_index,
                })
        return input_devices

    def refresh_devices(self):
        """Re-reads the list of devices (for devices plugged in after the app started)."""
        if not self.sounddevice:
            return
        device_name, channel = self.device_name, self.channel
        self.stop()
        try:
            self.sounddevice._terminate()
            self.sounddevice._initialize()
        except Exception as refresh_error:
            self.error = f"Could not refresh the audio inputs: {refresh_error}"
        if device_name is not None:
            self.start(device_name, channel)

    def find_device_index(self, device_name):
        all_devices = self.sounddevice.query_devices()
        if device_name:
            for device_index, device in enumerate(all_devices):
                if device["name"] == device_name and device.get("max_input_channels", 0) > 0:
                    return device_index
        default_input_index = self.sounddevice.default.device[0]
        if default_input_index is not None and default_input_index >= 0:
            return default_input_index
        for device_index, device in enumerate(all_devices):
            if device.get("max_input_channels", 0) > 0:
                return device_index
        return None

    def start(self, device_name, channel):
        """Starts listening to the named device (empty: the default input). Returns the status."""
        self.stop()
        with self.lock:
            self.error = None
            self.channel = max(0, int(channel))
        if not self.sounddevice:
            self.error = self.unavailable_reason
            return self.status()
        # Without permission macOS still opens the device, but sends only silence. Ask first, so the popup appears.
        if ask_for_microphone_permission() in ("denied", "restricted"):
            self.error = "permission"
            return self.status()
        try:
            device_index = self.find_device_index(device_name)
            if device_index is None:
                self.error = "No audio input found. Connect a microphone and click Refresh."
                return self.status()
            device = self.sounddevice.query_devices(device_index)
            channel_count = max(1, min(int(device["max_input_channels"]), 64))
            stream = self.sounddevice.RawInputStream(
                device=device_index, channels=channel_count, dtype="float32",
                blocksize=256, latency="low", callback=self.handle_audio_block,
            )
            stream.start()
            with self.lock:
                self.stream = stream
                self.device_name = device["name"]
                self.device_channel_count = channel_count
                if self.channel > channel_count:
                    self.channel = 0
                self.last_audio_time = time.time()
                self.started_time = time.time()
                self.has_received_sound = False
        except Exception as start_error:
            self.error = f"Could not open the audio input: {start_error}"
        return self.status()

    def handle_audio_block(self, input_data, frame_count, time_information, status_flags):
        samples = array.array("f")
        samples.frombytes(bytes(input_data))
        channel_count = self.device_channel_count or 1
        if self.channel and self.channel <= channel_count:
            channels_to_measure = [self.channel - 1]
        else:
            channels_to_measure = range(channel_count)
        loudest_mean_square = 0.0
        for channel_index in channels_to_measure:
            channel_samples = samples[channel_index::channel_count]
            if channel_samples:
                mean_square = sum(sample * sample for sample in channel_samples) / len(channel_samples)
                loudest_mean_square = max(loudest_mean_square, mean_square)
        decibels = 10.0 * math.log10(loudest_mean_square) if loudest_mean_square > 1e-10 else SILENCE_DECIBELS
        if not self.has_received_sound and any(samples):
            self.has_received_sound = True
        with self.lock:
            self.current_decibels = decibels
            self.loudest_since_read = max(self.loudest_since_read, decibels)
            self.last_audio_time = time.time()

    def read_level(self):
        with self.lock:
            level = self.loudest_since_read
            self.loudest_since_read = SILENCE_DECIBELS
            return round(max(level, SILENCE_DECIBELS), 1)

    def status(self):
        with self.lock:
            listening = self.stream is not None
            return {
                "available": self.sounddevice is not None,
                "listening": listening,
                "deviceName": self.device_name if listening else "",
                "channelCount": self.device_channel_count if listening else 0,
                "channel": self.channel,
                "error": self.error,
                # True when the stream runs but no audio has arrived for a while.
                "stalled": listening and time.time() - self.last_audio_time > 2.0,
                # True when audio arrives but every sample is exactly zero: real microphones always have some noise,
                # so this means macOS is blocking access (or the input is muted in hardware).
                "onlyDigitalSilence": listening and not self.has_received_sound and time.time() - self.started_time > 1.5,
                "permission": microphone_permission(),
            }

    def stop(self):
        with self.lock:
            stream = self.stream
            self.stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


# --------------------------------------------------------------------------------------------
# The combined avatar video: silent on top, speaking below, in one file
# --------------------------------------------------------------------------------------------

def even_number(number):
    return max(2, int(number) // 2 * 2)


def combined_video_key(silent_information, speaking_information):
    """Changes whenever either video file changes, so an outdated combined video is never used."""
    identity = "|".join(f"{information['path']}:{information['modifiedTime']}:{information['sizeBytes']}"
                        for information in (silent_information, speaking_information))
    return f"{zlib.crc32(identity.encode('utf-8')):08x}{len(identity):04x}"


class CombinedAvatarJob:
    """
    Stacks the silent video on top of the speaking video in one new video, with ffmpeg.
    The window plays this one video and only shows its top or bottom half, so both halves always come
    from the same decoded frame: switching is frame-exact by construction and can never drift.

    * Both halves get the silent video's size (the speaking video is scaled to fit, centered).
    * The shorter video loops until the longer one ends, so the combined video is as long as the longer one.
    * Very tall results (above what Macs decode in hardware as H.264) use H.265 instead.
    """

    def __init__(self, ffmpeg_path, available_encoders, silent_information, speaking_information, output_path):
        self.lock = threading.Lock()
        self.output_path = output_path
        self.temporary_path = output_path + ".partial.mp4"
        self.single_width = even_number(silent_information["width"])
        self.single_height = even_number(silent_information["height"])
        self.frame_rate = max(silent_information.get("frameRate") or 30, speaking_information.get("frameRate") or 30)
        self.duration = max(silent_information["duration"], speaking_information["duration"])
        self.use_hevc = (self.single_width > 4096 or self.single_height * 2 > 2304) and "libx265" in available_encoders
        if not self.use_hevc and (self.single_width > 4096 or self.single_height * 2 > 2304):
            # No H.265 encoder: scale down to fit H.264 hardware decoding.
            scale_factor = min(4096 / self.single_width, 1152 / self.single_height)
            self.single_width = even_number(self.single_width * scale_factor)
            self.single_height = even_number(self.single_height * scale_factor)
        self.state = "done" if os.path.exists(output_path) else "idle"
        self.progress = 1.0 if self.state == "done" else 0.0
        self.message = ""
        self.process = None
        self.cancel_requested = False
        self.recent_error_lines = collections.deque(maxlen=8)
        self.command = self.build_command(ffmpeg_path, silent_information, speaking_information)

    def build_command(self, ffmpeg_path, silent_information, speaking_information):
        width, height = self.single_width, self.single_height
        fit_half = (f"fps={self.frame_rate:.6f},scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p")
        filter_graph = f"[0:v]{fit_half}[top];[1:v]{fit_half}[bottom];[top][bottom]vstack=inputs=2[stacked]"
        if self.use_hevc:
            encoder_arguments = ["-c:v", "libx265", "-preset", "fast", "-crf", "18", "-tag:v", "hvc1", "-x265-params", "log-level=error"]
        else:
            encoder_arguments = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16"]
        return [
            ffmpeg_path, "-hide_banner", "-nostdin", "-y",
            "-stream_loop", "-1", "-i", silent_information["path"],
            "-stream_loop", "-1", "-i", speaking_information["path"],
            "-filter_complex", filter_graph, "-map", "[stacked]", "-t", f"{self.duration:.6f}",
            *encoder_arguments, "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats", "-f", "mp4", self.temporary_path,
        ]

    def status(self):
        with self.lock:
            return {"state": self.state, "progress": round(self.progress, 4), "message": self.message,
                    "singleWidth": self.single_width, "singleHeight": self.single_height, "duration": self.duration}

    def start(self):
        with self.lock:
            if self.state in ("running", "done"):
                return
            COMBINED_VIDEOS_DIRECTORY.mkdir(parents=True, exist_ok=True)
            self.state = "running"
            self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        print("Combining:", " ".join(shlex.quote(part) for part in self.command))
        threading.Thread(target=self.collect_error_output, daemon=True).start()
        threading.Thread(target=self.follow_progress, daemon=True).start()

    def collect_error_output(self):
        for error_line in self.process.stderr:
            if error_line.strip():
                self.recent_error_lines.append(error_line.rstrip())

    def follow_progress(self):
        for progress_line in self.process.stdout:
            key, _, value = progress_line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms"):
                try:
                    with self.lock:
                        self.progress = max(0.0, min(0.999, int(value) / 1_000_000.0 / self.duration))
                except ValueError:
                    continue
        return_code = self.process.wait()
        with self.lock:
            if self.cancel_requested:
                self.state = "cancelled"
                remove_file_quietly(self.temporary_path)
            elif return_code == 0 and os.path.exists(self.temporary_path):
                os.replace(self.temporary_path, self.output_path)
                self.state = "done"
                self.progress = 1.0
            else:
                self.state = "failed"
                self.message = self.recent_error_lines[-1] if self.recent_error_lines else "Could not combine the videos."
                remove_file_quietly(self.temporary_path)

    def cancel(self):
        with self.lock:
            if self.state == "running" and self.process is not None:
                self.cancel_requested = True
                self.process.terminate()


def prune_combined_videos(keys_in_use):
    """Removes combined videos that no avatar uses anymore."""
    if not COMBINED_VIDEOS_DIRECTORY.exists():
        return
    for combined_path in COMBINED_VIDEOS_DIRECTORY.iterdir():
        if combined_path.suffix == ".mp4" and combined_path.stem not in keys_in_use:
            remove_file_quietly(str(combined_path))


# --------------------------------------------------------------------------------------------
# macOS dialogs
# --------------------------------------------------------------------------------------------

def choose_video_file_with_dialog(start_directory, prompt_text):
    chosen_text = run_applescript(CHOOSE_FILE_APPLESCRIPT_LINES, [existing_directory_or_empty(start_directory), "no", prompt_text])
    chosen_paths = [line.strip() for line in (chosen_text or "").splitlines() if line.strip()]
    return chosen_paths[0] if chosen_paths else None


# --------------------------------------------------------------------------------------------
# Local web server that powers the window
# --------------------------------------------------------------------------------------------

class AvatarServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, request_handler_class):
        super().__init__(server_address, request_handler_class)
        self.session_token = secrets.token_urlsafe(24)
        self.last_activity_time = time.time()
        self.configuration_lock = threading.Lock()
        self.video_tools = find_video_tools()
        self.audio_monitor = AudioMonitor()
        self.videos_lock = threading.Lock()
        self.videos = {}            # (tab id, slot) -> video information
        self.combine_jobs = {}      # combined video key -> CombinedAvatarJob
        self.available_encoders = set()
        if self.video_tools["ffmpeg"]:
            try:
                encoder_listing = subprocess.run([self.video_tools["ffmpeg"], "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=15).stdout
                self.available_encoders = {line.split()[1] for line in encoder_listing.splitlines() if len(line.split()) > 1}
            except (OSError, subprocess.SubprocessError):
                pass
        self.is_stopping = False
        # Replaced in native window mode.
        self.bring_window_to_front = None
        self.request_quit = self.shutdown
        self.toggle_native_fullscreen = None
        self.set_native_obs_window = None

    def open_video(self, tab_identifier, slot, video_path):
        expanded_path = os.path.abspath(os.path.expanduser((video_path or "").strip()))
        if not os.path.isfile(expanded_path):
            raise InputMissingError(expanded_path)
        if self.video_tools["ffmpeg"]:
            video_information = read_video_information(self.video_tools, expanded_path)
        else:
            # Without ffmpeg the window reads size and length from the video itself.
            file_name = os.path.basename(expanded_path)
            video_information = {
                "path": expanded_path, "fileName": file_name, "directory": os.path.dirname(expanded_path),
                "stem": os.path.splitext(file_name)[0], "duration": None, "width": None, "height": None,
                "frameRate": None, "videoCodec": "", "hasAudio": False, "audioCodec": "",
                "sizeBytes": os.path.getsize(expanded_path), "modifiedTime": os.path.getmtime(expanded_path),
            }
        with self.videos_lock:
            self.videos[(tab_identifier, slot)] = video_information
        return video_information

    def video_for(self, tab_identifier, slot):
        with self.videos_lock:
            video_information = self.videos.get((tab_identifier, slot))
        if video_information is None:
            raise VideoToolError("No video chosen for this slot.")
        if not os.path.isfile(video_information["path"]):
            raise InputMissingError(video_information["path"])
        if os.path.getmtime(video_information["path"]) != video_information["modifiedTime"]:
            video_information = self.open_video(tab_identifier, slot, video_information["path"])
        return video_information

    def combine_job_for(self, tab_identifier, start_if_needed):
        """The tab's combined video job (an existing combined file counts as done), or None without ffmpeg."""
        if not self.video_tools["ffmpeg"]:
            return None
        silent_information = self.video_for(tab_identifier, "silent")
        speaking_information = self.video_for(tab_identifier, "speaking")
        if not all(information.get("duration") and information.get("width") for information in (silent_information, speaking_information)):
            return None
        key = combined_video_key(silent_information, speaking_information)
        with self.videos_lock:
            combine_job = self.combine_jobs.get(key)
            if combine_job is None:
                combine_job = CombinedAvatarJob(self.video_tools["ffmpeg"], self.available_encoders, silent_information,
                                                speaking_information, str(COMBINED_VIDEOS_DIRECTORY / f"{key}.mp4"))
                self.combine_jobs[key] = combine_job
        if start_if_needed:
            combine_job.start()
        return combine_job

    def forget_tab(self, tab_identifier):
        with self.videos_lock:
            for key in [key for key in self.videos if key[0] == tab_identifier]:
                del self.videos[key]

    def stop_all_jobs(self):
        with self.videos_lock:
            combine_jobs = list(self.combine_jobs.values())
        for combine_job in combine_jobs:
            combine_job.cancel()


class AvatarRequestHandler(BaseHTTPRequestHandler):
    server_version = "AvatarOfAmaredon/" + APPLICATION_VERSION

    def log_message(self, message_format, *message_arguments):
        pass

    # --- security: only accept requests addressed to this local server, from our own page ---

    def is_host_header_trusted(self):
        port_number = self.server.server_address[1]
        return self.headers.get("Host", "") in {f"127.0.0.1:{port_number}", f"localhost:{port_number}"}

    def is_api_request_authorized(self):
        return self.is_host_header_trusted() and secrets.compare_digest(
            self.headers.get("X-Session-Token", ""), self.server.session_token
        )

    def is_query_token_valid(self, query):
        return self.is_host_header_trusted() and secrets.compare_digest(query.get("token", [""])[0], self.server.session_token)

    # --- response helpers ---

    def send_bytes(self, body_bytes, content_type, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body_bytes)

    def send_json(self, payload, status_code=200):
        self.send_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status_code)

    def send_error_json(self, message, status_code, **extra_fields):
        self.send_json(dict({"error": message}, **extra_fields), status_code)

    def send_input_missing(self, missing_path):
        self.send_error_json(f"Video missing: {missing_path}", 410, inputMissing=True, path=missing_path)

    def read_json_body(self):
        content_length = int(self.headers.get("Content-Length", "0") or "0")
        if content_length <= 0:
            return {}
        return json.loads(self.rfile.read(content_length).decode("utf-8"))

    def voice_state(self):
        audio_monitor = self.server.audio_monitor
        return {"devices": audio_monitor.list_input_devices(), "status": audio_monitor.status()}

    # --- routes ---

    def do_GET(self):
        if not self.is_host_header_trusted():
            self.send_error_json("Forbidden", 403)
            return
        parsed_url = urlparse(self.path)
        request_path = parsed_url.path
        query = parse_qs(parsed_url.query)

        if request_path in ("/", "/index.html"):
            page_bytes = PAGE_HTML.replace("__SESSION_TOKEN__", self.server.session_token).encode("utf-8")
            self.send_bytes(page_bytes, "text/html; charset=utf-8")
            return
        if request_path == "/api/ping":
            self.send_json({"application": APPLICATION_NAME})
            return
        # The video player and the level stream can't send the token header, so it comes in the address.
        if request_path in ("/media", "/levels"):
            if not self.is_query_token_valid(query):
                self.send_error_json("Forbidden", 403)
                return
            self.server.last_activity_time = time.time()
            if request_path == "/media":
                self.send_media(query.get("tab", [""])[0], query.get("slot", ["silent"])[0])
            else:
                self.stream_levels()
            return
        if not self.is_api_request_authorized():
            self.send_error_json("Forbidden", 403)
            return
        self.server.last_activity_time = time.time()

        try:
            if request_path == "/api/state":
                with self.server.configuration_lock:
                    configuration = load_configuration()
                self.send_json({
                    "configuration": configuration,
                    "voice": self.voice_state(),
                    "ffmpegFound": bool(self.server.video_tools["ffmpeg"]),
                    "hasNativeWindow": self.server.toggle_native_fullscreen is not None,
                })
            elif request_path == "/api/voice":
                self.send_json(self.voice_state())
            elif request_path == "/api/combined-status":
                combine_job = self.server.combine_job_for(query.get("tab", [""])[0], start_if_needed=False)
                self.send_json({"combined": combine_job.status() if combine_job else None})
            else:
                self.send_error_json("Not found", 404)
        except InputMissingError as missing_error:
            self.send_input_missing(str(missing_error))
        except (VideoToolError, ValueError) as user_facing_error:
            self.send_error_json(str(user_facing_error), 400)

    def stream_levels(self):
        """Server-sent events: the voice level, many times per second, for as long as the window is open."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        audio_monitor = self.server.audio_monitor
        try:
            while not self.server.is_stopping:
                status = audio_monitor.status()
                message = {"level": audio_monitor.read_level(), "listening": status["listening"], "stalled": status["stalled"],
                           "onlyDigitalSilence": status["onlyDigitalSilence"]}
                self.wfile.write(f"data: {json.dumps(message)}\n\n".encode("utf-8"))
                self.wfile.flush()
                self.server.last_activity_time = time.time()
                time.sleep(1.0 / LEVEL_UPDATES_PER_SECOND)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def send_media(self, tab_identifier, slot):
        """Streams one of a tab's videos (or its combined video), supporting the byte ranges video players ask for."""
        try:
            if slot == "combined":
                combine_job = self.server.combine_job_for(tab_identifier, start_if_needed=False)
                if not combine_job or combine_job.status()["state"] != "done":
                    self.send_error_json("The combined video is not ready yet.", 404)
                    return
                media_path = combine_job.output_path
            else:
                media_path = self.server.video_for(tab_identifier, slot)["path"]
        except InputMissingError as missing_error:
            self.send_input_missing(str(missing_error))
            return
        except VideoToolError as video_error:
            self.send_error_json(str(video_error), 404)
            return

        file_size = os.path.getsize(media_path)
        first_byte, last_byte = 0, file_size - 1
        range_match = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        is_partial = range_match is not None and bool(range_match.group(1) or range_match.group(2))
        if is_partial:
            if range_match.group(1):
                first_byte = int(range_match.group(1))
                if range_match.group(2):
                    last_byte = min(int(range_match.group(2)), file_size - 1)
            else:
                first_byte = max(0, file_size - int(range_match.group(2)))
            if first_byte >= file_size or first_byte > last_byte:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", MEDIA_CONTENT_TYPES.get(os.path.splitext(media_path)[1].lower(), "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last_byte - first_byte + 1))
        if is_partial:
            self.send_header("Content-Range", f"bytes {first_byte}-{last_byte}/{file_size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(media_path, "rb") as media_file:
                media_file.seek(first_byte)
                bytes_left = last_byte - first_byte + 1
                while bytes_left > 0:
                    chunk = media_file.read(min(MEDIA_CHUNK_SIZE, bytes_left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    bytes_left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self.is_api_request_authorized():
            self.send_error_json("Forbidden", 403)
            return
        self.server.last_activity_time = time.time()
        request_path = urlparse(self.path).path
        try:
            request_body = self.read_json_body()
        except ValueError:
            self.send_error_json("Invalid JSON", 400)
            return

        try:
            if request_path == "/api/session":
                with self.server.configuration_lock:
                    configuration = load_configuration()
                    configuration.update({key: value for key, value in request_body.items()
                                          if key in ("theme", "voice", "tabs", "selectedTabId")})
                    save_configuration(normalize_configuration(configuration))
                self.send_json({"ok": True})

            elif request_path == "/api/prune-combined":
                # Called after the avatars are loaded: removes combined videos of avatars (or video versions) no longer used.
                keys_in_use = set()
                for tab_identifier in request_body.get("tabIds", []):
                    try:
                        keys_in_use.add(combined_video_key(self.server.video_for(str(tab_identifier), "silent"),
                                                           self.server.video_for(str(tab_identifier), "speaking")))
                    except (VideoToolError, InputMissingError):
                        continue
                with self.server.videos_lock:
                    running_keys = {key for key, combine_job in self.server.combine_jobs.items() if combine_job.status()["state"] == "running"}
                prune_combined_videos(keys_in_use | running_keys)
                self.send_json({"ok": True})

            elif request_path == "/api/voice-input":
                # Start listening to a device (by name; empty is the default input) and channel.
                self.server.audio_monitor.start(str(request_body.get("deviceName", "")), int(request_body.get("channel", 0)))
                self.send_json(self.voice_state())

            elif request_path == "/api/open-microphone-settings":
                open_microphone_settings()
                self.send_json({"ok": True})

            elif request_path == "/api/voice-refresh":
                self.server.audio_monitor.refresh_devices()
                self.send_json(self.voice_state())

            elif request_path == "/api/choose-video":
                with self.server.configuration_lock:
                    start_directory = load_configuration().get("lastVideoDirectory", "")
                start_directory = str(request_body.get("startDirectory", "")) or start_directory
                slot_label = "silent" if request_body.get("slot") == "silent" else "speaking"
                chosen_path = choose_video_file_with_dialog(start_directory, f"Choose the {slot_label} video")
                if chosen_path:
                    with self.server.configuration_lock:
                        configuration = load_configuration()
                        configuration["lastVideoDirectory"] = os.path.dirname(chosen_path)
                        save_configuration(configuration)
                self.send_json({"path": chosen_path})

            elif request_path == "/api/open-video":
                slot = str(request_body.get("slot", ""))
                if slot not in VIDEO_SLOTS:
                    raise VideoToolError("Unknown video slot.")
                self.send_json({"video": self.server.open_video(str(request_body.get("tabId", "")), slot, str(request_body.get("path", "")))})

            elif request_path == "/api/check-videos":
                results = {}
                for video_request in request_body.get("videos", []):
                    key = f"{video_request.get('tabId', '')}/{video_request.get('slot', '')}"
                    try:
                        results[key] = {"video": self.server.open_video(str(video_request.get("tabId", "")), str(video_request.get("slot", "")),
                                                                         str(video_request.get("path", "")))}
                    except InputMissingError as missing_error:
                        results[key] = {"inputMissing": True, "path": str(missing_error)}
                    except VideoToolError as video_error:
                        results[key] = {"error": str(video_error)}
                self.send_json({"results": results})

            elif request_path == "/api/combine":
                combine_job = self.server.combine_job_for(str(request_body.get("tabId", "")), start_if_needed=True)
                self.send_json({"combined": combine_job.status() if combine_job else None})

            elif request_path == "/api/close-tab":
                self.server.forget_tab(str(request_body.get("tabId", "")))
                self.send_json({"ok": True})

            elif request_path == "/api/fullscreen":
                if self.server.toggle_native_fullscreen is None:
                    raise VideoToolError("Use the browser's own fullscreen.")
                self.server.toggle_native_fullscreen()
                self.send_json({"ok": True})

            elif request_path == "/api/obs-mode":
                # Shrinks the window to its smallest size (or restores the earlier size). Only possible in the app's own window.
                resized = False
                if self.server.set_native_obs_window is not None:
                    resized = self.server.set_native_obs_window(bool(request_body.get("enabled")))
                self.send_json({"resized": resized})

            elif request_path == "/api/reveal":
                reveal_in_finder(str(request_body.get("path", "")))
                self.send_json({"ok": True})

            elif request_path == "/api/heartbeat":
                self.send_json({"ok": True})

            elif request_path == "/api/focus":
                self.send_json({"ok": True})
                if self.server.bring_window_to_front:
                    self.server.bring_window_to_front()

            elif request_path == "/api/quit":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.request_quit, daemon=True).start()

            else:
                self.send_error_json("Not found", 404)
        except InputMissingError as missing_error:
            self.send_input_missing(str(missing_error))
        except (VideoToolError, DialogUnavailableError, FileNotFoundError, ValueError) as user_facing_error:
            self.send_error_json(str(user_facing_error), 400)
        except OSError as operating_system_error:
            self.send_error_json(f"Something went wrong: {operating_system_error}", 500)


# --------------------------------------------------------------------------------------------
# Starting the app (single instance, native window or browser)
# --------------------------------------------------------------------------------------------

def stop_when_idle(server):
    while True:
        time.sleep(60)
        if time.time() - server.last_activity_time > IDLE_SHUTDOWN_SECONDS:
            server.shutdown()
            return


def create_server(port_number):
    candidate_ports = [port_number] if port_number else [PREFERRED_PORT_NUMBER, 0]
    last_error = None
    for candidate_port in candidate_ports:
        try:
            return AvatarServer(("127.0.0.1", candidate_port), AvatarRequestHandler)
        except OSError as binding_error:
            last_error = binding_error
    raise last_error


def run_application(use_native_window, open_browser, port_number):
    native_window_library = import_native_window_library() if use_native_window else None
    if use_native_window and native_window_library is None:
        print("pywebview is not available, so the window opens in your browser instead. "
              "Run the installer again (--install) to get the app's own window.")

    running_instance_information = read_running_instance_information()
    if running_instance_information:
        if ask_running_instance_to_come_forward(running_instance_information):
            return
        print(f"{APPLICATION_NAME} is already running at {running_instance_information['url']}")
        if open_browser or native_window_library is not None:
            webbrowser.open(running_instance_information["url"])
        return

    server = create_server(port_number)
    server_url = f"http://127.0.0.1:{server.server_address[1]}/"
    has_native_window = native_window_library is not None
    print(f"ffmpeg: {server.video_tools['ffmpeg'] or 'not found: switching works, but is not guaranteed frame-exact'}")
    print(f"Voice input: {'sounddevice ready' if server.audio_monitor.sounddevice else server.audio_monitor.unavailable_reason}")

    APPLICATION_SUPPORT_DIRECTORY.mkdir(parents=True, exist_ok=True)
    with open(RUNNING_INSTANCE_FILE_PATH, "w", encoding="utf-8") as running_instance_file:
        json.dump({"url": server_url, "token": server.session_token, "hasNativeWindow": has_native_window,
                   "processIdentifier": os.getpid()}, running_instance_file)
    os.chmod(RUNNING_INSTANCE_FILE_PATH, 0o600)

    try:
        if has_native_window:
            run_with_native_window(native_window_library, server, server_url)
        else:
            run_with_browser(server, server_url, open_browser)
    finally:
        server.is_stopping = True
        server.audio_monitor.stop()
        server.stop_all_jobs()
        server.server_close()
        remove_running_instance_file(server_url)
        print(f"{APPLICATION_NAME} stopped.")


def run_with_browser(server, server_url, open_browser):
    threading.Thread(target=stop_when_idle, args=(server,), daemon=True).start()
    print(f"{APPLICATION_NAME} is running at {server_url}  (press Control-C to stop)")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(server_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def run_with_native_window(webview, server, server_url):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"{APPLICATION_NAME} is running in its own window (server at {server_url})")
    application_window = webview.create_window(
        APPLICATION_NAME, server_url, width=1400, height=900, min_size=MINIMUM_WINDOW_SIZE, text_select=True,
        background_color="#1c1c1e",
    )
    size_before_obs_mode = {}

    def set_obs_window(enabled):
        """OBS mode: shrink to the smallest size the window allows (like dragging its corner in); afterwards, restore."""
        try:
            if enabled:
                if "size" not in size_before_obs_mode:
                    size_before_obs_mode["size"] = (application_window.width, application_window.height)
                application_window.resize(*MINIMUM_WINDOW_SIZE)
            elif "size" in size_before_obs_mode:
                application_window.resize(*size_before_obs_mode.pop("size"))
            return True
        except Exception as resize_error:
            print(f"(Could not resize the window: {resize_error})")
            return False

    def bring_window_to_front():
        try:
            application_window.restore()
            application_window.show()
        except Exception:
            pass
        if sys.platform == "darwin":
            try:
                from AppKit import NSApplication
                from PyObjCTools import AppHelper
                AppHelper.callAfter(lambda: NSApplication.sharedApplication().activateIgnoringOtherApps_(True))
            except Exception:
                pass

    def request_quit():
        try:
            application_window.destroy()
        except Exception:
            server.shutdown()

    server.bring_window_to_front = bring_window_to_front
    server.request_quit = request_quit
    server.toggle_native_fullscreen = application_window.toggle_fullscreen
    server.set_native_obs_window = set_obs_window

    prepare_macos_application_appearance()
    try:
        webview.start(private_mode=False)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


# --------------------------------------------------------------------------------------------
# Installing as a macOS application bundle
# --------------------------------------------------------------------------------------------

def draw_application_icon(output_path, icon_size=512):
    """Draws a round face with an open mouth and sound waves on a light rounded square."""

    def is_inside_rounded_rectangle(x, y, left, top, right, bottom, corner_radius):
        if x < left or x > right or y < top or y > bottom:
            return False
        nearest_x = min(max(x, left + corner_radius), right - corner_radius)
        nearest_y = min(max(y, top + corner_radius), bottom - corner_radius)
        return (x - nearest_x) ** 2 + (y - nearest_y) ** 2 <= corner_radius ** 2

    scale = icon_size / 1024.0
    body = (100 * scale, 100 * scale, 924 * scale, 924 * scale, 185 * scale)
    head_center, head_radius = (440 * scale, 520 * scale), 250 * scale
    eyes = [(360 * scale, 450 * scale), (520 * scale, 450 * scale)]
    eye_radius = 34 * scale
    mouth_center, mouth_radii = (440 * scale, 610 * scale), (80 * scale, 50 * scale)
    wave_center = (440 * scale, 520 * scale)
    waves = [(330 * scale, 22 * scale), (400 * scale, 22 * scale)]

    pixels = bytearray(icon_size * icon_size * 4)
    for y in range(icon_size):
        gradient_t = y / max(icon_size - 1, 1)
        background_color = (int(250 - 18 * gradient_t), int(250 - 16 * gradient_t), int(252 - 10 * gradient_t))
        for x in range(icon_size):
            pixel_x, pixel_y = x + 0.5, y + 0.5
            if not is_inside_rounded_rectangle(pixel_x, pixel_y, *body):
                continue
            pixel_color = background_color
            distance_to_wave_center = math.hypot(pixel_x - wave_center[0], pixel_y - wave_center[1])
            angle = math.degrees(math.atan2(pixel_y - wave_center[1], pixel_x - wave_center[0]))
            for wave_radius, wave_thickness in waves:
                if abs(distance_to_wave_center - wave_radius) <= wave_thickness / 2 and -40 <= angle <= 40:
                    pixel_color = (10, 132, 255)
            if math.hypot(pixel_x - head_center[0], pixel_y - head_center[1]) <= head_radius:
                pixel_color = (10, 132, 255)
                if any(math.hypot(pixel_x - eye_x, pixel_y - eye_y) <= eye_radius for eye_x, eye_y in eyes):
                    pixel_color = (255, 255, 255)
                if ((pixel_x - mouth_center[0]) / mouth_radii[0]) ** 2 + ((pixel_y - mouth_center[1]) / mouth_radii[1]) ** 2 <= 1:
                    pixel_color = (28, 28, 34)
            pixel_offset = (y * icon_size + x) * 4
            pixels[pixel_offset:pixel_offset + 4] = bytes((pixel_color[0], pixel_color[1], pixel_color[2], 255))
    write_png_file(output_path, icon_size, icon_size, pixels)


# A tiny native launcher, so macOS sees a real Mac program as the app. With only a shell script as the app's
# program, macOS can't tell which app asks for the microphone, and silently refuses (no popup, no Settings entry).
# It starts the app's Python with this program's script; Python keeps the app's identity, so the microphone
# permission is asked for, and listed, as "Avatar of Amaredon".
NATIVE_LAUNCHER_SOURCE = r"""
#include <fcntl.h>
#include <libgen.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

static const char *ENVIRONMENT_PYTHON = "__ENVIRONMENT_PYTHON__";
static const char *FALLBACK_PYTHON = "__FALLBACK_PYTHON__";
static const char *LOG_FILE = "__LOG_FILE__";
static const char *SCRIPT_NAME = "__SCRIPT_NAME__";

int main(int argument_count, char *arguments[]) {
    char executable_path[PATH_MAX];
    char resolved_path[PATH_MAX];
#ifdef __APPLE__
    uint32_t path_size = sizeof(executable_path);
    if (_NSGetExecutablePath(executable_path, &path_size) != 0) return 1;
#else
    ssize_t length = readlink("/proc/self/exe", executable_path, sizeof(executable_path) - 1);
    if (length < 0) return 1;
    executable_path[length] = 0;
#endif
    if (realpath(executable_path, resolved_path) == NULL) return 1;

    /* Contents/MacOS/<launcher>  ->  Contents/Resources/<script> */
    char script_path[PATH_MAX];
    snprintf(script_path, sizeof(script_path), "%s/../Resources/%s", dirname(resolved_path), SCRIPT_NAME);

    int log_descriptor = open(LOG_FILE, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (log_descriptor >= 0) {
        dup2(log_descriptor, STDOUT_FILENO);
        dup2(log_descriptor, STDERR_FILENO);
        close(log_descriptor);
    }

    if (access(ENVIRONMENT_PYTHON, X_OK) == 0) {
        char *python_arguments[] = {(char *)ENVIRONMENT_PYTHON, script_path, NULL};
        execv(ENVIRONMENT_PYTHON, python_arguments);
    }
    char *fallback_arguments[] = {(char *)FALLBACK_PYTHON, script_path, NULL};
    execv(FALLBACK_PYTHON, fallback_arguments);
    perror("Could not start Python");
    return 1;
}
"""


def c_string_literal_content(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def build_native_launcher(output_path, environment_python, fallback_python, script_name):
    """
    Builds the launcher with clang (part of Apple's command-line tools, which Homebrew installs).
    Returns True on success; otherwise the shell-script launcher is used.
    """
    if sys.platform == "darwin":
        # Without the command-line tools, /usr/bin/clang would open an install dialog: check quietly first.
        if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
            return False
    compiler = shutil.which("clang") or shutil.which("cc")
    if not compiler:
        return False
    source_text = (NATIVE_LAUNCHER_SOURCE
                   .replace("__ENVIRONMENT_PYTHON__", c_string_literal_content(environment_python or ""))
                   .replace("__FALLBACK_PYTHON__", c_string_literal_content(fallback_python))
                   .replace("__LOG_FILE__", c_string_literal_content(str(LOG_FILE_PATH)))
                   .replace("__SCRIPT_NAME__", c_string_literal_content(script_name)))
    with tempfile.TemporaryDirectory() as temporary_directory:
        source_path = os.path.join(temporary_directory, "launcher.c")
        with open(source_path, "w", encoding="utf-8") as source_file:
            source_file.write(source_text)
        architecture_arguments = ["-arch", "arm64", "-arch", "x86_64", "-mmacosx-version-min=10.15"] if sys.platform == "darwin" else []
        compile_result = subprocess.run([compiler, "-O2", *architecture_arguments, "-o", str(output_path), source_path],
                                        capture_output=True, text=True)
    if compile_result.returncode != 0:
        print(f"(Could not build the native launcher, using a script instead: {compile_result.stderr.strip()[:300]})")
        return False
    os.chmod(output_path, 0o755)
    return True


def set_up_python_environment():
    """
    Creates a private Python environment next to the settings with pywebview (the app's own window)
    and sounddevice (reading the voice input). Returns that environment's Python, or None.
    """
    environment_python = PYTHON_ENVIRONMENT_DIRECTORY / "bin" / "python3"
    packages_to_install = ["pywebview", "sounddevice"]
    homebrew_ffmpeg_path = find_tool("ffmpeg")
    if homebrew_ffmpeg_path:
        print(f"Using your installed ffmpeg: {homebrew_ffmpeg_path}")
    else:
        print("ffmpeg is not installed, so a copy of it is downloaded for the app (about 30-70 MB).")
        packages_to_install.append("imageio-ffmpeg")
    print("Setting up the app's own window (pywebview) and voice input (sounddevice)…")
    try:
        if not environment_python.exists():
            if PYTHON_ENVIRONMENT_DIRECTORY.exists():
                shutil.rmtree(PYTHON_ENVIRONMENT_DIRECTORY)
            APPLICATION_SUPPORT_DIRECTORY.mkdir(parents=True, exist_ok=True)
            subprocess.run([sys.executable, "-m", "venv", str(PYTHON_ENVIRONMENT_DIRECTORY)], check=True)
        subprocess.run([str(environment_python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", "pip"],
                       check=False)
        subprocess.run([str(environment_python), "-m", "pip", "install", "--disable-pip-version-check", "--upgrade",
                        *packages_to_install], check=True)
        subprocess.run([str(environment_python), "-c", "import webview"], check=True, capture_output=True)
        if sys.platform == "darwin":
            # Lets the app ask macOS for microphone access and show its popup. Not essential, so a failure is only reported.
            foundation_install_result = subprocess.run(
                [str(environment_python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade",
                 "pyobjc-framework-AVFoundation"], capture_output=True, text=True)
            if foundation_install_result.returncode != 0:
                print("(Could not add the microphone-permission helper; the app still works.)")
        return str(environment_python)
    except (subprocess.CalledProcessError, OSError) as environment_error:
        print(f"Could not finish setting up the private environment: {environment_error}")
        return None


def install_application_bundle(install_directory, open_after_install):
    install_directory = Path(os.path.expanduser(install_directory))
    install_directory.mkdir(parents=True, exist_ok=True)
    bundle_path = install_directory / f"{APPLICATION_NAME}.app"
    contents_directory = bundle_path / "Contents"
    executables_directory = contents_directory / "MacOS"
    resources_directory = contents_directory / "Resources"

    if bundle_path.exists():
        shutil.rmtree(bundle_path)
    executables_directory.mkdir(parents=True)
    resources_directory.mkdir(parents=True)
    shutil.copy2(Path(__file__).resolve(), resources_directory / "avatar_of_amaredon.py")

    environment_python_executable = set_up_python_environment()
    fallback_python_executable = sys.executable or "/usr/bin/python3"
    launcher_script = "\n".join([
        "#!/bin/bash",
        "# Starts Avatar of Amaredon. With pywebview available it runs in its own window;",
        "# otherwise it runs in the background and opens in the default browser.",
        'RESOURCES_DIRECTORY="$(cd "$(dirname "$0")/../Resources" && pwd)"',
        f'ENVIRONMENT_PYTHON={shlex.quote(environment_python_executable or "")}',
        f'FALLBACK_PYTHON={shlex.quote(fallback_python_executable)}',
        f'LOG_FILE={shlex.quote(str(LOG_FILE_PATH))}',
        'mkdir -p "$(dirname "$LOG_FILE")"',
        "# On Apple Silicon, always start Python natively: if this launcher runs under Rosetta (Intel mode),",
        "# Python would otherwise start as an Intel program and can't load Apple-Silicon-only parts such as sounddevice's.",
        'RUN_NATIVELY=""',
        'if [ "$(/usr/sbin/sysctl -n hw.optional.arm64 2>/dev/null)" = "1" ]; then RUN_NATIVELY="/usr/bin/arch -arm64"; fi',
        'if [ -n "$ENVIRONMENT_PYTHON" ] && [ -x "$ENVIRONMENT_PYTHON" ] && $RUN_NATIVELY "$ENVIRONMENT_PYTHON" -c "import webview" >/dev/null 2>&1; then',
        '  exec $RUN_NATIVELY "$ENVIRONMENT_PYTHON" "$RESOURCES_DIRECTORY/avatar_of_amaredon.py" >> "$LOG_FILE" 2>&1',
        "fi",
        'if [ ! -x "$FALLBACK_PYTHON" ]; then FALLBACK_PYTHON="/usr/bin/python3"; fi',
        'nohup $RUN_NATIVELY "$FALLBACK_PYTHON" "$RESOURCES_DIRECTORY/avatar_of_amaredon.py" --browser >> "$LOG_FILE" 2>&1 &',
        "exit 0",
        "",
    ])
    launcher_path = executables_directory / "AvatarOfAmaredon"
    LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    has_native_launcher = bool(environment_python_executable) and build_native_launcher(
        launcher_path, environment_python_executable, fallback_python_executable, "avatar_of_amaredon.py")
    if not has_native_launcher:
        launcher_path.write_text(launcher_script, encoding="utf-8")
        launcher_path.chmod(0o755)

    information_property_list = {
        "CFBundleName": APPLICATION_NAME,
        "CFBundleDisplayName": APPLICATION_NAME,
        "CFBundleIdentifier": APPLICATION_BUNDLE_IDENTIFIER,
        "CFBundleVersion": APPLICATION_VERSION,
        "CFBundleShortVersionString": APPLICATION_VERSION,
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "AvatarOfAmaredon",
        "LSMinimumSystemVersion": "10.15",
        "NSHighResolutionCapable": True,
        # Run as a native Apple Silicon app, never in Intel mode (Rosetta).
        "LSRequiresNativeExecution": True,
        "LSArchitecturePriority": ["arm64", "x86_64"],
        # macOS shows this when it asks for permission to use the microphone.
        "NSMicrophoneUsageDescription": "Avatar of Amaredon listens to your voice to switch between the silent and speaking video.",
    }
    try:
        if create_icns_file(str(resources_directory)):
            information_property_list["CFBundleIconFile"] = "AppIcon"
    except (subprocess.CalledProcessError, OSError) as icon_error:
        print(f"(Skipped the app icon: {icon_error})")
    with open(contents_directory / "Info.plist", "wb") as property_list_file:
        plistlib.dump(information_property_list, property_list_file)

    # A local signature gives macOS a stable identity for the app, so the microphone permission sticks.
    if shutil.which("codesign"):
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(bundle_path)], capture_output=True)

    print()
    print(f"Installed: {bundle_path}")
    print("It opens in its own window." if environment_python_executable
          else "The private environment could not be set up, so the app opens in your browser instead.")
    if has_native_launcher:
        print("The first time it listens, macOS asks whether Avatar of Amaredon may use the microphone: click Allow.")
    else:
        print("Note: the native launcher could not be built (Apple's command-line tools are missing), so macOS may not")
        print("let the app use the microphone. Install them with: xcode-select --install, then run --install again.")
    print("You can open it from Spotlight, Launchpad or Finder, and drag it to the Dock.")
    if read_running_instance_information():
        print("Note: an older version is still running. Click Quit in its window, then reopen the app.")
    if open_after_install and sys.platform == "darwin":
        subprocess.run(["open", str(bundle_path)], check=False)


# --------------------------------------------------------------------------------------------
# The window (HTML, CSS and JavaScript)
# --------------------------------------------------------------------------------------------

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Avatar of Amaredon</title>
<style>
:root {
  color-scheme: light dark;
  --background: #f5f5f7;
  --panel: #ffffff;
  --panel-border: #e2e2e7;
  --text: #1d1d1f;
  --muted: #6e6e73;
  --accent: #0a84ff;
  --danger: #d70015;
  --warning: #b25000;
  --input-background: #ffffff;
  --input-border: #c7c7cc;
  --chip-background: #eef0f4;
  --row-hover: #f2f4f8;
  --error-background: #fff0f0;
  --accent-text: #ffffff;
  --frame-background: #000000;
  --track-background: #dcdce2;
}
@media (prefers-color-scheme: dark) {
  :root {
    --background: #1c1c1e;
    --panel: #2c2c2e;
    --panel-border: #3a3a3c;
    --text: #f5f5f7;
    --muted: #a1a1a6;
    --danger: #ff453a;
    --warning: #ffb340;
    --input-background: #1c1c1e;
    --input-border: #4a4a4e;
    --chip-background: #3a3a3c;
    --row-hover: #38383b;
    --error-background: #3a2222;
    --track-background: #48484c;
  }
}
/* Witness theme: deep teal background, warm tan text, green accents. */
html[data-theme="witness"] {
  color-scheme: dark;
  --background: #041c21;
  --panel: #062329;
  --panel-border: #0f3b41;
  --text: #d1b897;
  --muted: #7f9b8f;
  --accent: #44b340;
  --accent-text: #041c21;
  --danger: #ff6e5c;
  --warning: #e0c060;
  --input-background: #031a1e;
  --input-border: #18505a;
  --chip-background: #0b3335;
  --row-hover: #0b3335;
  --error-background: #3a1c18;
  --frame-background: #01100f;
  --track-background: #0f3b41;
}
/* Covenant theme: Blender-style slate-blue greys, soft light text, Blender blue highlights, tight corners. */
html[data-theme="covenant"] {
  color-scheme: dark;
  --background: #1a1c23;
  --panel: #262932;
  --panel-border: #333744;
  --text: #dcdde1;
  --muted: #959aa6;
  --accent: #4772b3;
  --accent-text: #ffffff;
  --danger: #e5625c;
  --warning: #f5a142;
  --input-background: #1d1f26;
  --input-border: #3b404d;
  --chip-background: #353946;
  --row-hover: #30343f;
  --error-background: #3a2427;
  --frame-background: #111217;
  --track-background: #3b404d;
}
html[data-theme="covenant"] .panel,
html[data-theme="covenant"] .preview-card,
html[data-theme="covenant"] .output-path-box { border-radius: 6px; }
html[data-theme="covenant"] button,
html[data-theme="covenant"] input[type="text"],
html[data-theme="covenant"] select,
html[data-theme="covenant"] .frame-box { border-radius: 4px; }
* { box-sizing: border-box; }
body {
  margin: 0;
  font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Helvetica Neue", Helvetica, sans-serif;
  background: var(--background);
  color: var(--text);
}
header {
  position: sticky; top: 0; z-index: 20;
  display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: center; gap: 16px;
  padding: 10px 20px;
  background: color-mix(in srgb, var(--panel) 92%, transparent);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--panel-border);
}
header h1 { font-size: 16px; font-weight: 650; margin: 0; white-space: nowrap; }
.header-left, .header-center, .header-right { display: flex; align-items: center; gap: 10px; min-width: 0; }
.header-right { justify-content: flex-end; }
#tools-text { color: var(--muted); font-size: 12px; white-space: nowrap; }
#status-text { color: var(--muted); font-size: 12px; flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
#status-text.error { color: var(--danger); }
.panel {
  background: var(--panel);
  border: 1px solid var(--panel-border);
  border-radius: 12px;
  padding: 16px;
  margin-bottom: 20px;
}
.panel-title-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.panel h2 { font-size: 11px; font-weight: 650; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); margin: 0; }
.help { color: var(--muted); font-size: 12px; margin: 0 0 10px; }
input[type="text"], select {
  font: inherit; color: var(--text);
  background: var(--input-background);
  border: 1px solid var(--input-border);
  border-radius: 6px;
  padding: 5px 8px;
  min-width: 0;
}
/* Draw dropdowns ourselves: WebKit (the app's window) otherwise uses the shaded macOS button look.
   The chevron is two small triangles in the theme's muted color. */
select {
  -webkit-appearance: none;
  appearance: none;
  padding-right: 26px;
  background-color: var(--input-background);
  background-image:
    linear-gradient(45deg, transparent 50%, var(--muted) 50%),
    linear-gradient(135deg, var(--muted) 50%, transparent 50%);
  background-position: calc(100% - 14px) 52%, calc(100% - 9px) 52%;
  background-size: 5px 5px, 5px 5px;
  background-repeat: no-repeat;
  cursor: pointer;
}
select:hover { border-color: var(--muted); }
input[type="text"]:focus, select:focus { outline: 2px solid color-mix(in srgb, var(--accent) 60%, transparent); outline-offset: 0; border-color: var(--accent); }
.monospace { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
button {
  font: inherit; color: var(--text);
  background: var(--chip-background);
  border: 1px solid transparent;
  border-radius: 6px;
  padding: 5px 10px;
  cursor: pointer;
  white-space: nowrap;
}
button:hover { filter: brightness(0.96); }
@media (prefers-color-scheme: dark) { button:hover { filter: brightness(1.15); } }
button.primary { background: var(--accent); color: var(--accent-text); }
button.danger-text { background: transparent; color: var(--danger); }
button.small { padding: 3px 8px; font-size: 12px; }
button:disabled { opacity: 0.35; cursor: default; filter: none; }
.field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; }
.field > label, .field-label { font-size: 12px; color: var(--muted); }
.field-row { display: flex; gap: 6px; align-items: center; }
.field-row > input { flex: 1; }
.field-pair { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.field-pair select, .field > select { width: 100%; }
.video-name { font-weight: 650; font-size: 14px; word-break: break-word; margin: 10px 0 2px; }
.video-facts { color: var(--muted); font-size: 12px; }
.error-box { background: var(--error-background); color: var(--danger); border-radius: 8px; padding: 8px 12px; margin-top: 10px; font-size: 12px; }
.error-box code { color: inherit; }
.output-path-box {
  border: 1px solid var(--panel-border);
  background: var(--input-background);
  border-radius: 8px;
  padding: 8px 10px;
  word-break: break-all;
  user-select: text; -webkit-user-select: text;
}
.output-path-box .output-folder { color: var(--muted); }
.output-path-box .output-file { font-weight: 650; }
.output-facts { color: var(--muted); font-size: 12px; margin-top: 8px; }
.notes { list-style: none; padding: 0; margin: 8px 0 0; display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.notes li { padding-left: 16px; position: relative; color: var(--muted); }
.notes li::before { content: "•"; position: absolute; left: 4px; }
.notes li.warning { color: var(--warning); }
.notes li.error { color: var(--danger); }
#export-button { width: 100%; padding: 9px 12px; font-size: 14px; font-weight: 600; }
.progress-track { height: 8px; border-radius: 999px; background: var(--track-background); overflow: hidden; margin-top: 12px; }
.progress-fill { height: 100%; width: 0; background: var(--accent); transition: width 0.25s; }
.export-status-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 8px; font-size: 12px; color: var(--muted); }
.export-status-row.done { color: var(--text); }
.export-status-row.failed { color: var(--danger); }
.export-actions { display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap; }
.hidden { display: none !important; }

/* Main area: start and end previews with the timeline below. */
.clip-panel { display: flex; flex-direction: column; }
.clip-title-row { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.clip-title { font-size: 16px; font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.clip-length { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.previews { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
@media (max-width: 1100px) { .previews { grid-template-columns: 1fr; } }
.preview-card { border: 1px solid var(--panel-border); border-radius: 10px; padding: 10px; display: flex; flex-direction: column; gap: 8px; min-height: 0; }
.preview-heading { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.preview-heading strong { font-size: 14px; }
.preview-heading span { color: var(--muted); font-size: 11px; }
.frame-box {
  position: relative;
  background: var(--frame-background);
  border-radius: 6px;
  overflow: hidden;
  aspect-ratio: var(--video-aspect, 16 / 9);
  max-height: 46vh;
  width: 100%;
}
.frame-box img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; display: block; }
.frame-box .frame-message { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; color: #8e8e93; font-size: 12px; }
.frame-box.loading::after {
  content: ""; position: absolute; top: 8px; right: 8px; width: 12px; height: 12px; border-radius: 50%;
  border: 2px solid rgba(255,255,255,0.35); border-top-color: #ffffff; animation: spin 0.7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.time-row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.time-row input { width: 120px; font-variant-numeric: tabular-nums; text-align: center; font-size: 14px; }
.step-buttons { display: flex; gap: 4px; }
.step-buttons button { padding: 4px 8px; font-size: 12px; font-variant-numeric: tabular-nums; }
.timeline { margin-top: 18px; user-select: none; -webkit-user-select: none; }
.timeline-track {
  position: relative; height: 34px; border-radius: 8px; background: var(--track-background);
  cursor: pointer; touch-action: none;
}
.timeline-range { position: absolute; top: 0; bottom: 0; background: color-mix(in srgb, var(--accent) 45%, transparent); border-left: 2px solid var(--accent); border-right: 2px solid var(--accent); }
.timeline-handle {
  position: absolute; top: -4px; bottom: -4px; width: 12px; margin-left: -6px;
  border-radius: 4px; background: var(--accent); box-shadow: 0 1px 4px rgba(0,0,0,0.35); cursor: ew-resize;
}
.timeline-handle::after { content: ""; position: absolute; left: 5px; top: 10px; bottom: 10px; width: 2px; background: var(--accent-text); opacity: 0.8; border-radius: 1px; }
.timeline-labels { display: flex; justify-content: space-between; color: var(--muted); font-size: 11px; margin-top: 6px; font-variant-numeric: tabular-nums; }
.empty-state { text-align: center; padding: 60px 16px; color: var(--muted); }
.empty-state p { margin: 0 0 14px; }
.theme-picker { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: 12px; }
.theme-picker select { padding: 4px 26px 4px 8px; }
#disconnected-banner {
  display: none; position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
  background: var(--danger); color: white; padding: 10px 16px; border-radius: 10px; z-index: 50;
  box-shadow: 0 6px 20px rgba(0,0,0,0.2);
}
/* Tabs: one per video. */
.workspace { padding: 20px; }
.clip-tabs {
  display: flex; align-items: flex-end; gap: 4px;
  overflow-x: auto; margin-bottom: -1px; position: relative; z-index: 1; scrollbar-width: thin;
}
.clip-tab {
  display: inline-flex; align-items: center; gap: 8px;
  background: transparent; border: 1px solid transparent; border-bottom: none;
  border-radius: 10px 10px 0 0; padding: 7px 8px 7px 14px; color: var(--muted); flex: none; max-width: 280px;
}
.clip-tab:hover { color: var(--text); background: color-mix(in srgb, var(--panel) 55%, transparent); filter: none; }
.clip-tab.selected { background: var(--panel); border-color: var(--panel-border); color: var(--text); font-weight: 600; }
.clip-tab .tab-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.clip-tab .tab-badge {
  font-size: 11px; font-variant-numeric: tabular-nums; background: var(--chip-background);
  border-radius: 999px; padding: 1px 7px; font-weight: 500; color: var(--muted); flex: none;
}
.clip-tab .tab-badge.problem { color: var(--danger); font-weight: 700; }
.clip-tab .tab-badge.done { color: var(--accent); }
.clip-tab .tab-close {
  flex: none; width: 18px; height: 18px; border-radius: 4px; display: inline-flex; align-items: center; justify-content: center;
  color: var(--muted); font-size: 14px; line-height: 1; font-weight: 400;
}
.clip-tab .tab-close:hover { background: var(--chip-background); color: var(--danger); }
.clip-tab.add-tab { color: var(--accent); padding: 7px 14px; font-size: 15px; }
.tab-card { border-top-left-radius: 0; margin-bottom: 0; padding: 0; }
.tab-body { display: grid; grid-template-columns: var(--settings-width, 380px) 16px minmax(0, 1fr); }
@media (max-width: 1100px) {
  .tab-body { grid-template-columns: minmax(0, 1fr); }
  .column-resizer { display: none; }
}
.settings-column { padding: 16px; min-width: 0; }
.preview-column { padding: 16px 16px 16px 0; min-width: 0; display: flex; flex-direction: column; }
@media (max-width: 1100px) { .preview-column { padding: 0 16px 16px; } }
.settings-section { padding-bottom: 14px; margin-bottom: 14px; border-bottom: 1px solid var(--panel-border); }
.settings-section:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
.section-title-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
.section-title { font-size: 11px; font-weight: 650; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); }
.input-path-text { word-break: break-all; color: var(--muted); user-select: text; -webkit-user-select: text; }
.column-resizer { position: relative; cursor: col-resize; touch-action: none; }
.column-resizer::after {
  content: ""; position: absolute; top: 16px; bottom: 16px; left: 6px; width: 4px; border-radius: 2px;
  background: var(--panel-border); transition: background 0.15s;
}
.column-resizer:hover::after, body.resizing-column .column-resizer::after { background: var(--accent); }
body.resizing-column { cursor: col-resize; user-select: none; -webkit-user-select: none; }
.missing-box {
  flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center;
  gap: 10px; padding: 40px 20px; border: 1px dashed color-mix(in srgb, var(--danger) 55%, transparent); border-radius: 10px;
  background: color-mix(in srgb, var(--error-background) 60%, transparent);
}
.missing-box h3 { margin: 0; color: var(--danger); font-size: 16px; }
.missing-box p { margin: 0; color: var(--muted); max-width: 560px; }
.missing-box .missing-path { color: var(--text); word-break: break-all; }
.missing-box .button-row { display: flex; gap: 8px; margin-top: 6px; }
.inline-warning { background: var(--error-background); color: var(--danger); border-radius: 8px; padding: 6px 10px; font-size: 12px; margin-top: 8px; }
.loading-box { flex: 1; display: flex; align-items: center; justify-content: center; color: var(--muted); min-height: 200px; }
html[data-theme="covenant"] .clip-tab { border-radius: 6px 6px 0 0; }
html[data-theme="covenant"] .tab-card { border-top-left-radius: 0; }
html[data-theme="covenant"] .clip-tab.selected { box-shadow: inset 0 2px 0 var(--accent); }
.checkbox-label { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); cursor: pointer; user-select: none; -webkit-user-select: none; }
/* Voice strip: input, channel, level meter with threshold, hold time. */
.voice-strip { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; padding: 12px 16px; margin-bottom: 16px; }
.voice-group { display: flex; align-items: center; gap: 8px; }
.voice-group > .field-label { white-space: nowrap; }
#voice-device-select { max-width: 280px; }
.meter-group { flex: 1; min-width: 280px; display: flex; flex-direction: column; gap: 4px; }
.meter-row { display: flex; align-items: center; gap: 10px; }
.meter { position: relative; flex: 1; height: 14px; border-radius: 7px; background: var(--track-background); overflow: hidden; }
.meter-fill { position: absolute; left: 0; top: 0; bottom: 0; width: 0; background: var(--muted); border-radius: 7px; transition: background 0.08s; }
.meter-fill.above { background: var(--accent); }
.meter-threshold { position: absolute; top: -2px; bottom: -2px; width: 3px; margin-left: -1px; background: var(--text); border-radius: 2px; }
.meter-value { font-variant-numeric: tabular-nums; font-size: 12px; color: var(--muted); width: 64px; text-align: right; white-space: nowrap; }
input[type="range"] { accent-color: var(--accent); }
#threshold-slider { flex: 1; margin: 0; }
#hold-slider { width: 120px; }
.voice-message { flex-basis: 100%; font-size: 12px; color: var(--warning); }
.voice-message.error { color: var(--danger); }
.voice-message:empty { display: none; }
.speaking-indicator { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); white-space: nowrap; }
.speaking-indicator .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--track-background); transition: background 0.06s; }
.speaking-indicator.speaking { color: var(--text); }
.speaking-indicator.speaking .dot { background: var(--accent); box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 30%, transparent); }
#current-avatar-name { font-weight: 600; font-size: 13px; color: var(--muted); max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* The avatar stage: two videos on top of each other; only the top one is seen. */
.stage-column { padding: 16px 16px 16px 0; min-width: 0; display: flex; flex-direction: column; }
@media (max-width: 1100px) { .stage-column { padding: 0 16px 16px; } }
.stage {
  position: relative; flex: 1; min-height: 320px; border-radius: 8px; overflow: hidden;
  background: var(--stage-background, #00ff00);
}
.stage video {
  position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain;
  background: var(--stage-background, #00ff00); z-index: 1;
}
.stage video.shown { z-index: 2; }
/* Frame-exact view: one combined video (silent on top, speaking below); the viewport shows one half. */
.avatar-viewport { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); overflow: hidden; background: var(--stage-background, #00ff00); z-index: 3; }
.avatar-viewport video { position: absolute; left: 0; top: 0; inset: auto; object-fit: fill; background: transparent; z-index: auto; }
.stage-badge {
  position: absolute; left: 12px; bottom: 12px; z-index: 6; display: flex; align-items: center; gap: 8px;
  background: rgba(0, 0, 0, 0.7); color: #e5e5ea; font-size: 12px; padding: 6px 10px; border-radius: 999px;
}
.stage-badge .progress-track { width: 90px; height: 6px; margin: 0; background: rgba(255,255,255,0.2); }
body.ui-hidden .stage-badge { display: none; }
.stage-message {
  position: absolute; inset: 0; z-index: 5; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 10px; text-align: center; padding: 24px; background: rgba(0, 0, 0, 0.72); color: #e5e5ea; font-size: 13px;
}
.stage-message h3 { margin: 0; font-size: 16px; color: #ffffff; }
.stage-message .monospace { word-break: break-all; color: #d0d0d6; }
.stage-message .progress-track { width: min(340px, 70%); background: rgba(255,255,255,0.2); margin-top: 0; }
.stage-message .button-row { display: flex; gap: 8px; }
.video-slot { margin-bottom: 12px; }
.video-slot:last-child { margin-bottom: 0; }
.video-slot-header { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 4px; }
.video-slot-header strong { font-size: 13px; }
.video-path { word-break: break-all; color: var(--muted); }
.color-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.color-row input[type="color"] { width: 38px; height: 28px; padding: 0 2px; border: 1px solid var(--input-border); border-radius: 6px; background: var(--input-background); cursor: pointer; }
.color-swatch { width: 24px; height: 24px; border-radius: 6px; border: 1px solid var(--input-border); padding: 0; cursor: pointer; }
.color-swatch.selected { outline: 2px solid var(--accent); outline-offset: 1px; }
.shortcut-help { color: var(--muted); font-size: 11px; line-height: 1.6; }
.shortcut-help kbd { font: inherit; font-size: 10px; border: 1px solid var(--input-border); border-radius: 4px; padding: 0 4px; background: var(--input-background); }

/* Hidden controls (and fullscreen): only the top bar and the avatar stay. */
body.ui-hidden .voice-strip,
body.ui-hidden .avatar-tabs,
body.ui-hidden .settings-column,
body.ui-hidden .column-resizer,
body.ui-hidden .header-left #status-text,
body.ui-hidden .theme-picker,
body.ui-hidden #quit-button { display: none !important; }
body.ui-hidden .workspace { padding: 0; }
body.ui-hidden .tab-card { border: none; border-radius: 0; background: transparent; }
body.ui-hidden .tab-body { grid-template-columns: minmax(0, 1fr) !important; }
body.ui-hidden .stage-column { padding: 0; }
body.ui-hidden .stage { border-radius: 0; min-height: 0; }
body:not(.ui-hidden) #current-avatar-name { display: none; }
/* OBS mode: like hidden controls, and the top bar goes too, so only the avatar is left to capture. */
body.obs-mode header { display: none; }
.obs-hint {
  position: fixed; left: 50%; top: 16px; transform: translateX(-50%); z-index: 60;
  background: rgba(0, 0, 0, 0.78); color: #ffffff; font-size: 12px; padding: 7px 12px; border-radius: 999px;
  transition: opacity 0.4s; pointer-events: none; white-space: nowrap;
}

/* On wide windows (and always when the controls are hidden) the app fills the window exactly. */
@media (min-width: 1101px) {
  body { height: 100vh; display: flex; flex-direction: column; overflow: hidden; }
  header { position: static; flex: none; }
  .workspace { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  .voice-strip, .avatar-tabs { flex: none; }
  #tab-content { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  .tab-card { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  .tab-body { flex: 1; min-height: 0; grid-template-rows: minmax(0, 1fr); }
  .settings-column { overflow-y: auto; min-height: 0; }
  .stage-column { min-height: 0; }
}
body.ui-hidden { height: 100vh; display: flex; flex-direction: column; overflow: hidden; }
body.ui-hidden header { position: static; flex: none; }
body.ui-hidden .workspace, body.ui-hidden #tab-content, body.ui-hidden .tab-card, body.ui-hidden .tab-body { flex: 1; min-height: 0; display: flex; flex-direction: column; }
body.ui-hidden .stage-column { flex: 1; min-height: 0; }
</style>
</head>
<body>
<header>
  <div class="header-left">
    <h1>Avatar of Amaredon</h1>
    <span id="current-avatar-name"></span>
    <span id="status-text">Loading…</span>
  </div>
  <div class="header-center">
    <span class="speaking-indicator" id="speaking-indicator"><span class="dot"></span><span id="speaking-text">Silent</span></span>
  </div>
  <div class="header-right">
    <label class="theme-picker" title="Theme">Theme
      <select id="theme-select">
        <option value="default">Default</option>
        <option value="witness">Witness</option>
        <option value="covenant">Covenant</option>
      </select>
    </label>
    <button id="obs-mode-button" class="small" title="Shrink the window and hide everything except the avatar, for capturing in OBS (O; O, Esc or double-click to leave)">OBS mode</button>
    <button id="toggle-ui-button" class="small" title="Hide or show the controls (H)">Hide UI</button>
    <button id="fullscreen-button" class="small" title="Fullscreen, with only the avatar and this bar (F; Esc to leave)">Fullscreen</button>
    <button id="quit-button" class="danger-text" title="Stop Avatar of Amaredon">Quit</button>
  </div>
</header>

<div class="workspace">
  <section class="panel voice-strip" aria-label="Voice input">
    <div class="voice-group">
      <span class="field-label">Voice input</span>
      <select id="voice-device-select" title="The microphone or input that is listened to"></select>
      <select id="voice-channel-select" title="Listen to all channels (the loudest counts) or to one channel"></select>
      <button id="voice-refresh-button" class="small" title="Look for inputs plugged in after the app started">Refresh</button>
    </div>
    <div class="meter-group">
      <div class="meter-row">
        <div class="meter" id="level-meter" title="Your voice level. The line is the threshold.">
          <div class="meter-fill" id="meter-fill"></div>
          <div class="meter-threshold" id="meter-threshold"></div>
        </div>
        <span class="meter-value" id="level-value">– dB</span>
      </div>
      <div class="meter-row">
        <input type="range" id="threshold-slider" min="-70" max="0" step="1" title="Threshold: louder than this shows the speaking video">
        <span class="meter-value" id="threshold-value"></span>
      </div>
    </div>
    <div class="voice-group" title="How long the speaking video stays after your voice drops below the threshold, so it doesn't flicker between words">
      <span class="field-label">Hold</span>
      <input type="range" id="hold-slider" min="0" max="1000" step="10">
      <span class="meter-value" id="hold-value"></span>
    </div>
    <div class="voice-message" id="voice-message"></div>
  </section>
  <nav class="clip-tabs avatar-tabs" id="avatar-tabs" aria-label="Avatars"></nav>
  <div id="tab-content"></div>
</div>

<div id="disconnected-banner">Lost connection to Avatar of Amaredon. Open the app again to continue.</div>

<script>
"use strict";

const SESSION_TOKEN = "__SESSION_TOKEN__";
const LEVEL_FLOOR_DECIBELS = -70;
const BACKGROUND_PRESETS = [["#00ff00", "Green screen"], ["#0000ff", "Blue screen"], ["#ff00ff", "Magenta"], ["#000000", "Black"], ["#ffffff", "White"]];

// ---------------------------------------------------------------- themes

const THEME_STORAGE_KEY = "avatarOfAmaredon.theme";
const AVAILABLE_THEMES = ["default", "witness", "covenant"];

function applyTheme(themeName) {
  const chosenTheme = AVAILABLE_THEMES.includes(themeName) ? themeName : "default";
  if (chosenTheme === "default") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", chosenTheme);
  document.getElementById("theme-select").value = chosenTheme;
  try { localStorage.setItem(THEME_STORAGE_KEY, chosenTheme); } catch (storageError) { /* ignore */ }
  return chosenTheme;
}

try { applyTheme(localStorage.getItem(THEME_STORAGE_KEY) || "default"); } catch (storageError) { /* ignore */ }

// ---------------------------------------------------------------- state

const state = {
  configuration: null,
  ffmpegFound: false,
  hasNativeWindow: false,
  voiceDevices: [],
  voiceStatus: null,
  tabs: [],
  selectedTabId: null,
  isSpeaking: false,
  lastLoudTime: 0,
  uiHidden: false,
  isFullscreen: false,
  uiHiddenBeforeFullscreen: false,
  obsMode: false,
  uiHiddenBeforeObsMode: false,
};

let renderGeneration = 0;
let avatarStage = null;

// ---------------------------------------------------------------- helpers

function element(identifier) { return document.getElementById(identifier); }

function createElement(tagName, properties = {}, children = []) {
  const createdElement = document.createElement(tagName);
  for (const [propertyName, propertyValue] of Object.entries(properties)) {
    if (propertyValue === undefined || propertyValue === null || propertyValue === false) continue;
    if (propertyName === "className") createdElement.className = propertyValue;
    else if (propertyName === "text") createdElement.textContent = propertyValue;
    else if (["value", "disabled", "selected", "muted", "loop"].includes(propertyName)) createdElement[propertyName] = propertyValue;
    else if (propertyName.startsWith("on") && typeof propertyValue === "function") createdElement.addEventListener(propertyName.slice(2).toLowerCase(), propertyValue);
    else createdElement.setAttribute(propertyName, propertyValue);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    createdElement.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return createdElement;
}

function setStatus(message, isError = false) {
  const statusElement = element("status-text");
  statusElement.textContent = message;
  statusElement.classList.toggle("error", isError);
}

class ApiError extends Error {
  constructor(message, statusCode, payload) {
    super(message);
    this.statusCode = statusCode;
    this.payload = payload || {};
  }
  get isInputMissing() { return this.statusCode === 410 || Boolean(this.payload.inputMissing); }
}

async function callApi(path, body) {
  const requestOptions = {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Session-Token": SESSION_TOKEN, "Content-Type": "application/json" },
  };
  if (body !== undefined) requestOptions.body = JSON.stringify(body);
  const response = await fetch(path, requestOptions);
  let responsePayload = {};
  try { responsePayload = await response.json(); } catch (parseError) { /* ignore */ }
  if (!response.ok) throw new ApiError(responsePayload.error || `Request failed (${response.status})`, response.status, responsePayload);
  return responsePayload;
}

function generateIdentifier() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "avatar-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
}

function fileNameFromPath(filePath) { return filePath.replace(/\/+$/, "").split("/").pop() || filePath; }
function directoryFromPath(filePath) { const parts = filePath.split("/"); parts.pop(); return parts.join("/") || "/"; }

function formatSeconds(seconds) { return seconds === null || seconds === undefined ? "?" : `${seconds.toFixed(seconds < 10 ? 2 : 1)} s`; }

function formatFrameRate(frameRate) {
  if (!frameRate) return null;
  return `${Number.isInteger(frameRate) ? frameRate : frameRate.toFixed(2)} fps`;
}

function selectedTab() { return state.tabs.find(tab => tab.id === state.selectedTabId) || null; }
function avatarDisplayName(tab) { return tab.name.trim() || "Untitled avatar"; }

// ---------------------------------------------------------------- saving

let saveTimer = null;

function scheduleSessionSave() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveSessionNow, 400);
}

async function saveSessionNow() {
  clearTimeout(saveTimer);
  try {
    await callApi("/api/session", {
      theme: state.configuration.theme,
      voice: state.configuration.voice,
      selectedTabId: state.selectedTabId || "",
      tabs: state.tabs.map(tab => ({
        id: tab.id, name: tab.name, silentPath: tab.silentPath, speakingPath: tab.speakingPath, backgroundColor: tab.backgroundColor,
      })),
    });
  } catch (requestError) {
    setStatus("Could not save: " + requestError.message, true);
  }
}

// ---------------------------------------------------------------- voice input

function renderVoiceControls() {
  const voice = state.configuration.voice;
  const deviceSelect = element("voice-device-select");
  deviceSelect.replaceChildren();
  const defaultDevice = state.voiceDevices.find(device => device.isDefault);
  deviceSelect.append(createElement("option", { value: "", text: defaultDevice ? `Default input (${defaultDevice.name})` : "Default input" }));
  for (const device of state.voiceDevices) deviceSelect.append(createElement("option", { value: device.name, text: device.name }));
  if (voice.deviceName && !state.voiceDevices.some(device => device.name === voice.deviceName)) {
    deviceSelect.append(createElement("option", { value: voice.deviceName, text: `${voice.deviceName} (not connected)` }));
  }
  deviceSelect.value = voice.deviceName;

  const channelSelect = element("voice-channel-select");
  channelSelect.replaceChildren();
  const listenedDevice = state.voiceDevices.find(device => device.name === (voice.deviceName || (defaultDevice && defaultDevice.name)));
  const channelCount = listenedDevice ? listenedDevice.channels : (state.voiceStatus && state.voiceStatus.channelCount) || 1;
  channelSelect.append(createElement("option", { value: "0", text: channelCount > 1 ? "All channels" : "Channel 1" }));
  if (channelCount > 1) for (let channel = 1; channel <= channelCount; channel += 1) channelSelect.append(createElement("option", { value: String(channel), text: `Channel ${channel}` }));
  channelSelect.value = String(voice.channel <= channelCount ? voice.channel : 0);
  channelSelect.disabled = channelCount <= 1;

  element("threshold-slider").value = String(voice.thresholdDecibels);
  element("threshold-value").textContent = `${voice.thresholdDecibels} dB`;
  element("meter-threshold").style.left = `${levelToPercent(voice.thresholdDecibels)}%`;
  element("hold-slider").value = String(voice.holdMilliseconds);
  element("hold-value").textContent = `${voice.holdMilliseconds} ms`;
  renderVoiceMessage();
}

function renderVoiceMessage() {
  const messageElement = element("voice-message");
  const status = state.voiceStatus;
  messageElement.classList.remove("error");
  messageElement.replaceChildren();
  if (!status) return;
  const settingsButton = () => createElement("button", { className: "small", style: "margin-left:8px", text: "Open Microphone Settings",
    onClick: () => callApi("/api/open-microphone-settings", {}).catch(() => {}) });
  const isBlocked = status.error === "permission" || status.permission === "denied" || status.permission === "restricted";
  if (isBlocked) {
    messageElement.classList.add("error");
    messageElement.append("macOS is blocking microphone access for this app. In System Settings → Privacy & Security → Microphone, switch on Avatar of Amaredon (it may be listed as Python), then quit and reopen the app.", settingsButton());
  } else if (!status.available || status.error) {
    messageElement.classList.add("error");
    messageElement.textContent = status.error || "Voice input is not available.";
  } else if (status.onlyDigitalSilence) {
    messageElement.append("This input sends perfect silence, which usually means macOS is blocking microphone access (or the device is muted). In System Settings → Privacy & Security → Microphone, switch on Avatar of Amaredon (it may be listed as Python), then quit and reopen the app.", settingsButton());
  } else if (status.stalled) {
    messageElement.textContent = "No sound is arriving from this input. Try another input, or click Refresh.";
  }
}

async function startListening() {
  const voice = state.configuration.voice;
  try {
    const response = await callApi("/api/voice-input", { deviceName: voice.deviceName, channel: voice.channel });
    state.voiceDevices = response.devices;
    state.voiceStatus = response.status;
  } catch (requestError) {
    state.voiceStatus = { available: false, error: requestError.message };
  }
  renderVoiceControls();
}

function levelToPercent(decibels) {
  return Math.max(0, Math.min(100, ((decibels - LEVEL_FLOOR_DECIBELS) / -LEVEL_FLOOR_DECIBELS) * 100));
}

let shownMeterLevel = LEVEL_FLOOR_DECIBELS;

/** Called for every level update (about 60 per second): moves the meter and decides speaking or silent. */
function handleLevel(levelDecibels) {
  const voice = state.configuration.voice;
  const now = performance.now();
  const isAboveThreshold = levelDecibels >= voice.thresholdDecibels;
  if (isAboveThreshold) state.lastLoudTime = now;
  const shouldSpeak = isAboveThreshold || (state.isSpeaking && now - state.lastLoudTime < voice.holdMilliseconds);
  if (shouldSpeak !== state.isSpeaking) {
    state.isSpeaking = shouldSpeak;
    element("speaking-indicator").classList.toggle("speaking", shouldSpeak);
    element("speaking-text").textContent = shouldSpeak ? "Speaking" : "Silent";
    if (avatarStage) avatarStage.setSpeaking(shouldSpeak);
  }
  // The meter rises instantly and falls back smoothly, so it is easy to read.
  shownMeterLevel = Math.max(levelDecibels, shownMeterLevel - 1.5);
  element("meter-fill").style.width = `${levelToPercent(shownMeterLevel)}%`;
  element("meter-fill").classList.toggle("above", isAboveThreshold);
  element("level-value").textContent = levelDecibels <= -99 ? "– dB" : `${Math.round(levelDecibels)} dB`;
}

function connectLevelStream() {
  const levelStream = new EventSource(`/levels?token=${encodeURIComponent(SESSION_TOKEN)}`);
  let lastWarnings = "";
  levelStream.onmessage = messageEvent => {
    const message = JSON.parse(messageEvent.data);
    handleLevel(message.level);
    const warnings = `${message.stalled}/${message.onlyDigitalSilence}`;
    if (state.voiceStatus && warnings !== lastWarnings) {
      lastWarnings = warnings;
      state.voiceStatus.stalled = message.stalled;
      state.voiceStatus.onlyDigitalSilence = message.onlyDigitalSilence;
      renderVoiceMessage();
    }
  };
}

function setUpVoiceControls() {
  element("voice-device-select").addEventListener("change", changeEvent => {
    state.configuration.voice.deviceName = changeEvent.target.value;
    state.configuration.voice.channel = 0;
    startListening();
    scheduleSessionSave();
  });
  element("voice-channel-select").addEventListener("change", changeEvent => {
    state.configuration.voice.channel = Number(changeEvent.target.value);
    startListening();
    scheduleSessionSave();
  });
  element("voice-refresh-button").addEventListener("click", async () => {
    try {
      const response = await callApi("/api/voice-refresh", {});
      state.voiceDevices = response.devices;
      state.voiceStatus = response.status;
    } catch (requestError) { setStatus(requestError.message, true); }
    renderVoiceControls();
  });
  element("threshold-slider").addEventListener("input", inputEvent => {
    state.configuration.voice.thresholdDecibels = Number(inputEvent.target.value);
    element("threshold-value").textContent = `${state.configuration.voice.thresholdDecibels} dB`;
    element("meter-threshold").style.left = `${levelToPercent(state.configuration.voice.thresholdDecibels)}%`;
    scheduleSessionSave();
  });
  element("hold-slider").addEventListener("input", inputEvent => {
    state.configuration.voice.holdMilliseconds = Number(inputEvent.target.value);
    element("hold-value").textContent = `${state.configuration.voice.holdMilliseconds} ms`;
    scheduleSessionSave();
  });
}

// ---------------------------------------------------------------- avatars (tabs)

function createSlotState(videoPath) {
  return { path: videoPath, status: videoPath ? "loading" : "empty", video: null, errorMessage: "" };
}

function createTab(savedTab = {}) {
  const tab = {
    id: savedTab.id || generateIdentifier(),
    name: savedTab.name !== undefined ? savedTab.name : `Avatar ${state.tabs.length + 1}`,
    silentPath: savedTab.silentPath || "",
    speakingPath: savedTab.speakingPath || "",
    backgroundColor: savedTab.backgroundColor || BACKGROUND_PRESETS[0][0],
  };
  tab.slots = { silent: createSlotState(tab.silentPath), speaking: createSlotState(tab.speakingPath) };
  return tab;
}

async function loadSlot(tab, slotName) {
  const slot = tab.slots[slotName];
  slot.path = slotName === "silent" ? tab.silentPath : tab.speakingPath;
  if (!slot.path) { slot.status = "empty"; slot.video = null; return; }
  slot.status = "loading";
  try {
    const response = await callApi("/api/open-video", { tabId: tab.id, slot: slotName, path: slot.path });
    slot.video = response.video;
    slot.status = "ready";
    slot.errorMessage = "";
  } catch (requestError) {
    slot.video = null;
    slot.status = requestError.isInputMissing ? "missing" : "error";
    slot.errorMessage = requestError.message;
  }
}

async function loadTab(tab) {
  await Promise.all(["silent", "speaking"].map(slotName => loadSlot(tab, slotName)));
  renderTabBar();
  if (tab.id === state.selectedTabId) renderSelectedTab();
}

function addAvatar() {
  const tab = createTab();
  state.tabs.push(tab);
  state.selectedTabId = tab.id;
  renderTabBar();
  renderSelectedTab();
  scheduleSessionSave();
}

async function chooseVideo(tab, slotName) {
  const currentPath = slotName === "silent" ? tab.silentPath : tab.speakingPath;
  const otherPath = slotName === "silent" ? tab.speakingPath : tab.silentPath;
  const startDirectory = currentPath ? directoryFromPath(currentPath) : (otherPath ? directoryFromPath(otherPath) : "");
  let chosenPath = null;
  try {
    chosenPath = (await callApi("/api/choose-video", { slot: slotName, startDirectory })).path;
  } catch (requestError) {
    setStatus(requestError.message, true);
    return;
  }
  if (!chosenPath) return;
  setVideoPath(tab, slotName, chosenPath);
}

async function setVideoPath(tab, slotName, videoPath) {
  if (slotName === "silent") tab.silentPath = videoPath; else tab.speakingPath = videoPath;
  await loadSlot(tab, slotName);
  renderTabBar();
  if (tab.id === state.selectedTabId) renderSelectedTab();
  scheduleSessionSave();
}

function selectTab(tabIdentifier) {
  if (state.selectedTabId === tabIdentifier) return;
  state.selectedTabId = tabIdentifier;
  renderTabBar();
  renderSelectedTab();
  scheduleSessionSave();
}

async function closeTab(tab) {
  if (!confirm(`Remove the avatar "${avatarDisplayName(tab)}"? (The video files are not touched.)`)) return;
  try { await callApi("/api/close-tab", { tabId: tab.id }); } catch (requestError) { /* the tab closes anyway */ }
  const closedIndex = state.tabs.indexOf(tab);
  state.tabs.splice(closedIndex, 1);
  if (state.selectedTabId === tab.id) {
    const neighborTab = state.tabs[Math.min(closedIndex, state.tabs.length - 1)];
    state.selectedTabId = neighborTab ? neighborTab.id : null;
  }
  renderTabBar();
  renderSelectedTab();
  scheduleSessionSave();
}

function tabHasProblem(tab) {
  return ["missing", "error"].includes(tab.slots.silent.status) || ["missing", "error"].includes(tab.slots.speaking.status);
}

function renderTabBar() {
  const tabBar = element("avatar-tabs");
  tabBar.replaceChildren();
  state.tabs.forEach((tab, tabIndex) => {
    tabBar.append(createElement("button", {
      className: "clip-tab" + (tab.id === state.selectedTabId ? " selected" : ""),
      title: `${avatarDisplayName(tab)}${tabIndex < 9 ? ` (key ${tabIndex + 1})` : ""}`,
      role: "tab",
      onClick: () => selectTab(tab.id),
    }, [
      createElement("span", { className: "tab-label", text: avatarDisplayName(tab) }),
      tabHasProblem(tab) ? createElement("span", { className: "tab-badge problem", text: "!", title: "A video is missing or can't be used" }) : null,
      createElement("span", { className: "tab-close", text: "×", title: "Remove avatar", role: "button",
        onClick: clickEvent => { clickEvent.stopPropagation(); closeTab(tab); } }),
    ]));
  });
  tabBar.append(createElement("button", { className: "clip-tab add-tab", text: "+", title: "Add an avatar", onClick: addAvatar }));
  const tab = selectedTab();
  element("current-avatar-name").textContent = tab ? avatarDisplayName(tab) : "";
}

// ---------------------------------------------------------------- the selected avatar

function renderSelectedTab() {
  renderGeneration += 1;
  if (avatarStage) { avatarStage.dispose(); avatarStage = null; }
  const container = element("tab-content");
  container.replaceChildren();
  const tab = selectedTab();
  if (!tab) {
    container.append(createElement("section", { className: "panel" }, createElement("div", { className: "empty-state" }, [
      createElement("p", { text: "No avatars yet. An avatar is two looping videos: one silent, one speaking." }),
      createElement("button", { className: "primary", text: "Add an avatar", onClick: addAvatar }),
    ])));
    return;
  }
  const settingsColumn = createElement("div", { className: "settings-column" }, [
    buildAvatarSection(tab),
    buildVideosSection(tab),
    buildBackgroundSection(tab),
    createElement("div", { className: "settings-section shortcut-help" }, [
      createElement("kbd", { text: "O" }), " OBS mode · ", createElement("kbd", { text: "F" }), " fullscreen · ", createElement("kbd", { text: "H" }), " hide or show the controls · ",
      createElement("kbd", { text: "Esc" }), " leave OBS mode or fullscreen · ", createElement("kbd", { text: "1" }), "–", createElement("kbd", { text: "9" }), " switch avatar",
    ]),
  ]);
  const columnResizer = createElement("div", { className: "column-resizer", title: "Drag to resize · double-click to reset", role: "separator" });
  const stage = createElement("div", { className: "stage", id: "stage" });
  container.append(createElement("section", { className: "panel tab-card" }, [
    createElement("div", { className: "tab-body" }, [settingsColumn, columnResizer, createElement("div", { className: "stage-column" }, stage)]),
  ]));
  setUpColumnResizer(columnResizer, settingsColumn);
  document.documentElement.style.setProperty("--stage-background", tab.backgroundColor);
  renderStage(tab);
}

function buildAvatarSection(tab) {
  const nameInput = createElement("input", { type: "text", value: tab.name, placeholder: "Avatar name" });
  nameInput.addEventListener("input", () => { tab.name = nameInput.value; renderTabBar(); scheduleSessionSave(); });
  return createElement("div", { className: "settings-section" }, [
    createElement("div", { className: "section-title-row" }, createElement("span", { className: "section-title", text: "Avatar" })),
    createElement("div", { className: "field" }, [createElement("label", { text: "Name" }), nameInput]),
  ]);
}

function describeVideo(video) {
  if (!video) return "";
  const facts = [];
  if (video.width) facts.push(`${video.width}×${video.height}`);
  if (formatFrameRate(video.frameRate)) facts.push(formatFrameRate(video.frameRate));
  if (video.duration) facts.push(formatSeconds(video.duration));
  if (video.videoCodec) facts.push(video.videoCodec.toUpperCase());
  return facts.join(" · ");
}

function buildVideosSection(tab) {
  const slotBlock = (slotName, label) => {
    const slot = tab.slots[slotName];
    const blockChildren = [
      createElement("div", { className: "video-slot-header" }, [
        createElement("strong", { text: label }),
        createElement("button", { className: "small", text: slot.status === "missing" ? "Locate…" : "Choose…", onClick: () => chooseVideo(tab, slotName) }),
      ]),
      slot.path ? createElement("div", { className: "video-path monospace", text: slot.path }) : createElement("div", { className: "help", text: "No video chosen yet." }),
    ];
    if (slot.status === "ready") blockChildren.push(createElement("div", { className: "video-facts", text: describeVideo(slot.video) }));
    if (slot.status === "missing") blockChildren.push(createElement("div", { className: "inline-warning", text: "This video is missing (moved, renamed, deleted, or on a disconnected drive)." }));
    if (slot.status === "error") blockChildren.push(createElement("div", { className: "inline-warning", text: slot.errorMessage }));
    return createElement("div", { className: "video-slot" }, blockChildren);
  };
  const section = createElement("div", { className: "settings-section" }, [
    createElement("div", { className: "section-title-row" }, createElement("span", { className: "section-title", text: "Videos" })),
    slotBlock("silent", "Silent video"),
    slotBlock("speaking", "Speaking video"),
  ]);
  const silentVideo = tab.slots.silent.video;
  const speakingVideo = tab.slots.speaking.video;
  if (silentVideo && speakingVideo && silentVideo.duration && speakingVideo.duration && Math.abs(silentVideo.duration - speakingVideo.duration) > 0.05) {
    section.append(createElement("ul", { className: "notes" }, createElement("li", { className: "warning",
      text: `The videos have different lengths (${formatSeconds(silentVideo.duration)} and ${formatSeconds(speakingVideo.duration)}). Switching still continues at the same moment, but the two loops restart at different times.` })));
  }
  return section;
}

function buildBackgroundSection(tab) {
  const colorInput = createElement("input", { type: "color", value: tab.backgroundColor, title: "Pick any color" });
  const swatches = BACKGROUND_PRESETS.map(([presetColor, presetName]) => createElement("button", {
    className: "color-swatch" + (presetColor === tab.backgroundColor ? " selected" : ""), title: presetName, style: `background:${presetColor}`,
    onClick: () => setBackground(presetColor),
  }));
  function setBackground(color) {
    tab.backgroundColor = color;
    colorInput.value = color;
    swatches.forEach((swatch, swatchIndex) => swatch.classList.toggle("selected", BACKGROUND_PRESETS[swatchIndex][0] === color));
    document.documentElement.style.setProperty("--stage-background", color);
    scheduleSessionSave();
  }
  colorInput.addEventListener("input", () => setBackground(colorInput.value.toLowerCase()));
  return createElement("div", { className: "settings-section" }, [
    createElement("div", { className: "section-title-row" }, createElement("span", { className: "section-title", text: "Background" })),
    createElement("p", { className: "help", text: "Shown around the video and through transparent areas. A green or blue screen is easy to remove in OBS with a Chroma Key filter." }),
    createElement("div", { className: "color-row" }, [...swatches, colorInput]),
  ]);
}

// ---------------------------------------------------------------- the stage: two videos, always on the same frame

function stageMessage(children) {
  return createElement("div", { className: "stage-message" }, children);
}

function renderStage(tab) {
  const stage = element("stage");
  const silentSlot = tab.slots.silent;
  const speakingSlot = tab.slots.speaking;
  const problemSlot = ["silent", "speaking"].find(slotName => ["missing", "error"].includes(tab.slots[slotName].status));
  if (problemSlot) {
    const slot = tab.slots[problemSlot];
    stage.append(stageMessage([
      createElement("h3", { text: slot.status === "missing" ? `${problemSlot === "silent" ? "Silent" : "Speaking"} video missing` : "Can't use this video" }),
      createElement("div", { className: "monospace", text: slot.path }),
      createElement("div", { text: slot.status === "missing"
        ? "It was moved, renamed or deleted, or its drive is not connected. Reconnect the drive and come back to this window, or locate the video."
        : slot.errorMessage }),
      createElement("div", { className: "button-row" }, createElement("button", { className: "primary", text: slot.status === "missing" ? "Locate video…" : "Choose another video…",
        onClick: () => chooseVideo(tab, problemSlot) })),
    ]));
    return;
  }
  if (silentSlot.status === "empty" || speakingSlot.status === "empty") {
    stage.append(stageMessage([
      createElement("h3", { text: "Choose this avatar's videos" }),
      createElement("div", { text: "One video for when you're silent and one for when you're speaking. Ideally both have the same length, so they loop together." }),
      createElement("div", { className: "button-row" }, [
        silentSlot.status === "empty" ? createElement("button", { className: "primary", text: "Choose silent video…", onClick: () => chooseVideo(tab, "silent") }) : null,
        speakingSlot.status === "empty" ? createElement("button", { className: silentSlot.status === "empty" ? "" : "primary", text: "Choose speaking video…", onClick: () => chooseVideo(tab, "speaking") }) : null,
      ]),
    ]));
    return;
  }
  if (silentSlot.status !== "ready" || speakingSlot.status !== "ready") {
    stage.append(stageMessage([createElement("div", { text: "Reading the videos…" })]));
    return;
  }
  avatarStage = createStageController(tab, stage);
}

/**
 * The temporary view while the combined video is being made (or the only view without ffmpeg):
 * plays the silent and the speaking video at the same time, stacked on top of each other.
 * Switching only changes which one is on top. The video underneath is kept in step continuously:
 * small differences are evened out by playing it slightly faster or slower, big ones by jumping.
 * This is close (within about a frame) but, unlike the combined video, not guaranteed frame-exact.
 */
function createPairStage(tab, stage) {
  const videos = {};
  let isDisposed = false;
  let shownSlot = state.isSpeaking ? "speaking" : "silent";
  let wantedSlot = shownSlot;
  let isSwitching = false;
  let hasStarted = false;
  let syncHandle = null;
  let messageElement = null;
  const switchRecords = [];

  const frameDuration = () => 1 / Math.max(tab.slots.silent.video.frameRate || 30, tab.slots.speaking.video.frameRate || 30);
  const mediaUrl = slotName => `/media?tab=${encodeURIComponent(tab.id)}&slot=${slotName}&token=${encodeURIComponent(SESSION_TOKEN)}`;
  const otherSlot = slotName => slotName === "silent" ? "speaking" : "silent";

  function showMessage(children) {
    if (messageElement) { messageElement.remove(); messageElement = null; }
    if (children) { messageElement = stageMessage(children); stage.append(messageElement); }
  }

  for (const slotName of ["silent", "speaking"]) {
    const video = createElement("video", { muted: true, loop: true, playsinline: "", preload: "auto", "data-slot": slotName });
    video.muted = true;
    video.addEventListener("error", () => handlePlaybackError(slotName));
    video.addEventListener("loadeddata", startWhenBothReady);
    videos[slotName] = video;
    stage.append(video);
    video.src = mediaUrl(slotName);
  }
  videos[shownSlot].classList.add("shown");

  function handlePlaybackError(slotName) {
    if (isDisposed) return;
    showMessage(state.ffmpegFound
      ? [createElement("div", { text: `The ${slotName} video's format can't play directly. The avatar appears as soon as the combined version is ready.` })]
      : [createElement("h3", { text: "This video can't be played here" }), createElement("div", { className: "monospace", text: tab.slots[slotName].path }),
         createElement("div", { text: "Install ffmpeg (brew install ffmpeg) or run the installer again, so the app can convert it." })]);
  }

  /** Starts both videos together from the first frame, once both can play. */
  function startWhenBothReady() {
    if (isDisposed || hasStarted) return;
    if (videos.silent.readyState < 2 || videos.speaking.readyState < 2) return;
    hasStarted = true;
    showMessage(null);
    for (const video of Object.values(videos)) { video.currentTime = 0; video.playbackRate = 1; }
    Promise.all(Object.values(videos).map(video => video.play())).catch(() => {
      showMessage([createElement("div", { text: "Click to start the avatar." }), createElement("button", { className: "primary", text: "Start", onClick: () => { hasStarted = false; startWhenBothReady(); } })]);
    });
    scheduleSync();
  }

  /** Where the hidden video should be: the shown video's time, wrapped to the hidden video's length. */
  function targetTimeFor(hiddenVideo, shownTime) {
    const hiddenDuration = hiddenVideo.duration;
    return isFinite(hiddenDuration) && hiddenDuration > 0 ? shownTime % hiddenDuration : shownTime;
  }

  /** The difference from the hidden video to the target, taking the loop into account (positive: the hidden one is behind). */
  function wrappedDifference(targetTime, hiddenTime, hiddenDuration) {
    let difference = targetTime - hiddenTime;
    if (isFinite(hiddenDuration) && hiddenDuration > 0) {
      if (difference > hiddenDuration / 2) difference -= hiddenDuration;
      if (difference < -hiddenDuration / 2) difference += hiddenDuration;
    }
    return difference;
  }

  function keepHiddenVideoInStep(shownTime) {
    if (isSwitching) return;
    const hiddenVideo = videos[otherSlot(shownSlot)];
    if (hiddenVideo.readyState < 2 || hiddenVideo.seeking) return;
    const difference = wrappedDifference(targetTimeFor(hiddenVideo, shownTime), hiddenVideo.currentTime, hiddenVideo.duration);
    if (Math.abs(difference) > 0.25) {
      hiddenVideo.currentTime = targetTimeFor(hiddenVideo, shownTime + 0.03);
      hiddenVideo.playbackRate = 1;
    } else if (Math.abs(difference) > frameDuration() * 0.25) {
      hiddenVideo.playbackRate = 1 + Math.max(-0.2, Math.min(0.2, difference * 4));
    } else if (hiddenVideo.playbackRate !== 1) {
      hiddenVideo.playbackRate = 1;
    }
  }

  function scheduleSync() {
    if (isDisposed) return;
    const shownVideo = videos[shownSlot];
    if (shownVideo.requestVideoFrameCallback) {
      syncHandle = { video: shownVideo, frameCallback: shownVideo.requestVideoFrameCallback((now, metadata) => {
        keepHiddenVideoInStep(metadata.mediaTime);
        scheduleSync();
      }) };
    } else {
      syncHandle = { animationFrame: requestAnimationFrame(() => { keepHiddenVideoInStep(shownVideo.currentTime); scheduleSync(); }) };
    }
  }

  function cancelSync() {
    if (!syncHandle) return;
    if (syncHandle.frameCallback !== undefined && syncHandle.video.cancelVideoFrameCallback) syncHandle.video.cancelVideoFrameCallback(syncHandle.frameCallback);
    if (syncHandle.animationFrame !== undefined) cancelAnimationFrame(syncHandle.animationFrame);
    syncHandle = null;
  }

  function bringToTop(slotName) {
    const currentVideo = videos[shownSlot];
    const nextVideo = videos[slotName];
    switchRecords.push({ to: slotName, difference: wrappedDifference(targetTimeFor(nextVideo, currentVideo.currentTime), nextVideo.currentTime, nextVideo.duration) });
    nextVideo.playbackRate = 1;
    nextVideo.classList.add("shown");
    currentVideo.classList.remove("shown");
    shownSlot = slotName;
    cancelSync();
    scheduleSync();
  }

  /** Switches to the other video. If it has drifted more than half a frame, it jumps to the right frame first. */
  function switchTo(slotName) {
    wantedSlot = slotName;
    if (isDisposed || isSwitching || slotName === shownSlot) return;
    const currentVideo = videos[shownSlot];
    const nextVideo = videos[slotName];
    if (!hasStarted || nextVideo.readyState < 2) { bringToTop(slotName); return; }
    const difference = wrappedDifference(targetTimeFor(nextVideo, currentVideo.currentTime), nextVideo.currentTime, nextVideo.duration);
    if (Math.abs(difference) <= frameDuration() / 2) { bringToTop(slotName); return; }
    isSwitching = true;
    nextVideo.addEventListener("seeked", () => {
      isSwitching = false;
      if (isDisposed) return;
      bringToTop(slotName);
      if (wantedSlot !== shownSlot) switchTo(wantedSlot);
    }, { once: true });
    nextVideo.currentTime = targetTimeFor(nextVideo, currentVideo.currentTime);
  }

  return {
    mode: "pair",
    setSpeaking(isSpeaking) { switchTo(isSpeaking ? "speaking" : "silent"); },
    switchRecords,
    videos,
    dispose() {
      isDisposed = true;
      cancelSync();
      showMessage(null);
      for (const video of Object.values(videos)) { video.pause(); video.removeAttribute("src"); video.load(); video.remove(); }
    },
  };
}

/**
 * The frame-exact view: one combined video with the silent video on top and the speaking video below.
 * A viewport shows only one half; switching moves the video by exactly one half, so the new picture is
 * always the same frame of the same decoded video. One pixel row is trimmed at each half's edge so the
 * neighbouring half can never bleed into view when the picture is scaled.
 */
function createCombinedStage(tab, stage, combined, onPlaying) {
  const viewport = createElement("div", { className: "avatar-viewport" });
  const video = createElement("video", { muted: true, loop: true, playsinline: "", preload: "auto", "data-slot": "combined" });
  video.muted = true;
  viewport.append(video);
  stage.append(viewport);
  let isDisposed = false;
  let showsSpeaking = state.isSpeaking;
  let halfHeight = 0;
  const trimPixels = 1;

  function layout() {
    const stageBounds = stage.getBoundingClientRect();
    const aspectRatio = combined.singleWidth / combined.singleHeight;
    let width = stageBounds.width;
    let height = width / aspectRatio;
    if (height > stageBounds.height) { height = stageBounds.height; width = height * aspectRatio; }
    halfHeight = height;
    viewport.style.width = `${width}px`;
    viewport.style.height = `${Math.max(0, height - 2 * trimPixels)}px`;
    video.style.width = `${width}px`;
    video.style.height = `${height * 2}px`;
    placeVideo();
  }

  function placeVideo() {
    video.style.transform = `translateY(${-(showsSpeaking ? halfHeight : 0) - trimPixels}px)`;
  }

  const resizeObserver = new ResizeObserver(layout);
  resizeObserver.observe(stage);
  layout();
  video.addEventListener("loadeddata", () => {
    if (isDisposed) return;
    video.play().catch(() => { /* retried on the next user action */ });
  });
  video.addEventListener("playing", () => { if (!isDisposed && onPlaying) { onPlaying(); onPlaying = null; } });
  video.src = `/media?tab=${encodeURIComponent(tab.id)}&slot=combined&token=${encodeURIComponent(SESSION_TOKEN)}`;

  return {
    mode: "combined",
    video,
    setSpeaking(isSpeaking) { showsSpeaking = isSpeaking; placeVideo(); },
    dispose() {
      isDisposed = true;
      resizeObserver.disconnect();
      video.pause(); video.removeAttribute("src"); video.load();
      viewport.remove();
    },
  };
}

/**
 * Runs the stage for one avatar: asks for the combined video; until it is ready (or without ffmpeg)
 * the pair view plays, and as soon as the combined video plays it takes over without a gap.
 */
function createStageController(tab, stage) {
  let isDisposed = false;
  let current = null;
  let pending = null;
  let badge = null;
  let pollTimer = null;

  function showBadge(progress) {
    if (!badge) { badge = createElement("div", { className: "stage-badge" }); stage.append(badge); }
    const percentage = Math.round(progress * 100);
    badge.replaceChildren(
      createElement("span", { text: `Making the frame-exact version… ${percentage}%`, title: "Until it's ready, switching is close but not guaranteed frame-exact." }),
      createElement("div", { className: "progress-track" }, createElement("div", { className: "progress-fill", style: `width:${percentage}%` })),
    );
  }

  function removeBadge() { if (badge) { badge.remove(); badge = null; } }

  function useCombined(combined) {
    if (isDisposed || pending) return;
    pending = createCombinedStage(tab, stage, combined, () => {
      if (isDisposed) return;
      if (current) current.dispose();
      current = pending;
      pending = null;
      current.setSpeaking(state.isSpeaking);
      removeBadge();
    });
    pending.setSpeaking(state.isSpeaking);
  }

  function followCombine(combined) {
    if (isDisposed || !combined) return;
    if (combined.state === "done") { useCombined(combined); return; }
    if (combined.state === "failed" || combined.state === "cancelled") {
      if (!badge) { badge = createElement("div", { className: "stage-badge" }); stage.append(badge); }
      badge.replaceChildren(createElement("span", { text: "Could not make the frame-exact version: " + (combined.message || combined.state) }));
      return;
    }
    showBadge(combined.progress || 0);
    pollTimer = setTimeout(async () => {
      try { followCombine((await callApi(`/api/combined-status?tab=${encodeURIComponent(tab.id)}`)).combined); }
      catch (requestError) { if (requestError.isInputMissing) checkVideos(); else followCombine(combined); }
    }, 400);
  }

  (async () => {
    let combined = null;
    if (state.ffmpegFound) {
      try { combined = (await callApi("/api/combine", { tabId: tab.id })).combined; }
      catch (requestError) { if (requestError.isInputMissing) { checkVideos(); return; } }
    }
    if (isDisposed) return;
    if (combined && combined.state === "done") { useCombined(combined); return; }
    current = createPairStage(tab, stage);
    followCombine(combined);
  })();

  return {
    get mode() { return current ? current.mode : "starting"; },
    get inner() { return current; },
    setSpeaking(isSpeaking) {
      if (current) current.setSpeaking(isSpeaking);
      if (pending) pending.setSpeaking(isSpeaking);
    },
    dispose() {
      isDisposed = true;
      clearTimeout(pollTimer);
      if (current) current.dispose();
      if (pending) pending.dispose();
      removeBadge();
    },
  };
}

function markSlotMissing(tab, slotName) {
  tab.slots[slotName].status = "missing";
  tab.slots[slotName].video = null;
  renderTabBar();
  if (tab.id === state.selectedTabId) renderSelectedTab();
}

// ---------------------------------------------------------------- noticing moved, deleted or returned videos

let isCheckingVideos = false;

async function checkVideos() {
  const videosToCheck = [];
  for (const tab of state.tabs) for (const slotName of ["silent", "speaking"]) {
    const slot = tab.slots[slotName];
    if (slot.path && ["ready", "missing", "error"].includes(slot.status)) videosToCheck.push({ tabId: tab.id, slot: slotName, path: slot.path });
  }
  if (!videosToCheck.length || isCheckingVideos) return;
  isCheckingVideos = true;
  try {
    const results = (await callApi("/api/check-videos", { videos: videosToCheck })).results;
    for (const tab of state.tabs) {
      let tabChanged = false;
      for (const slotName of ["silent", "speaking"]) {
        const result = results[`${tab.id}/${slotName}`];
        if (!result) continue;
        const slot = tab.slots[slotName];
        const previousStatus = slot.status;
        const previousModifiedTime = slot.video && slot.video.modifiedTime;
        if (result.inputMissing) { slot.status = "missing"; slot.video = null; }
        else if (result.error) { slot.status = "error"; slot.errorMessage = result.error; slot.video = null; }
        else { slot.status = "ready"; slot.video = result.video; }
        if (slot.status !== previousStatus || (slot.video && previousModifiedTime && slot.video.modifiedTime !== previousModifiedTime)) tabChanged = true;
      }
      if (tabChanged) {
        renderTabBar();
        if (tab.id === state.selectedTabId) renderSelectedTab();
      }
    }
  } catch (requestError) {
    // Tried again on the next focus.
  } finally {
    isCheckingVideos = false;
  }
}

// ---------------------------------------------------------------- hiding the controls and fullscreen

function setUiHidden(shouldHide) {
  state.uiHidden = shouldHide;
  document.body.classList.toggle("ui-hidden", shouldHide);
  element("toggle-ui-button").textContent = shouldHide ? "Show UI" : "Hide UI";
}

let obsHintTimer = null;

/** OBS mode: the window shrinks to its smallest size and only the avatar stays (no top bar either). */
async function setObsMode(shouldEnable) {
  if (shouldEnable === state.obsMode) return;
  if (shouldEnable) {
    if (state.isFullscreen) await setFullscreen(false);
    state.uiHiddenBeforeObsMode = state.uiHidden;
    state.obsMode = true;
    setUiHidden(true);
    document.body.classList.add("obs-mode");
    showObsHint();
  } else {
    state.obsMode = false;
    document.body.classList.remove("obs-mode");
    setUiHidden(state.uiHiddenBeforeObsMode);
    const hint = document.querySelector(".obs-hint");
    if (hint) hint.remove();
  }
  try { await callApi("/api/obs-mode", { enabled: shouldEnable }); } catch (requestError) { /* the browser can't be resized */ }
}

function showObsHint() {
  clearTimeout(obsHintTimer);
  const previousHint = document.querySelector(".obs-hint");
  if (previousHint) previousHint.remove();
  const hint = createElement("div", { className: "obs-hint", text: "OBS mode · press O or Esc, or double-click the avatar, to leave" });
  document.body.append(hint);
  obsHintTimer = setTimeout(() => { hint.style.opacity = "0"; setTimeout(() => hint.remove(), 450); }, 3000);
}

function updateFullscreenButton() {
  element("fullscreen-button").textContent = state.isFullscreen ? "Exit fullscreen" : "Fullscreen";
}

async function setFullscreen(shouldBeFullscreen) {
  if (shouldBeFullscreen === state.isFullscreen) return;
  if (shouldBeFullscreen) state.uiHiddenBeforeFullscreen = state.uiHidden;
  try {
    if (state.hasNativeWindow) {
      await callApi("/api/fullscreen", {});
    } else if (shouldBeFullscreen) {
      await document.documentElement.requestFullscreen();
    } else if (document.fullscreenElement) {
      await document.exitFullscreen();
    }
  } catch (fullscreenError) {
    setStatus("Fullscreen is not available here: " + fullscreenError.message, true);
    return;
  }
  state.isFullscreen = shouldBeFullscreen;
  setUiHidden(shouldBeFullscreen ? true : state.uiHiddenBeforeFullscreen);
  updateFullscreenButton();
}

// Keep the button right when fullscreen is left another way (the green window button, or the browser's own Esc).
document.addEventListener("fullscreenchange", () => {
  if (!state.hasNativeWindow && !document.fullscreenElement && state.isFullscreen) {
    state.isFullscreen = false;
    setUiHidden(state.uiHiddenBeforeFullscreen);
    updateFullscreenButton();
  }
});
let resizeCheckTimer = null;
window.addEventListener("resize", () => {
  if (!state.hasNativeWindow) return;
  clearTimeout(resizeCheckTimer);
  resizeCheckTimer = setTimeout(() => {
    const fillsScreen = window.innerWidth >= screen.width - 1 && window.innerHeight >= screen.height - 1;
    if (state.isFullscreen && !fillsScreen) { state.isFullscreen = false; setUiHidden(state.uiHiddenBeforeFullscreen); updateFullscreenButton(); }
    else if (!state.isFullscreen && fillsScreen) { state.isFullscreen = true; state.uiHiddenBeforeFullscreen = state.uiHidden; updateFullscreenButton(); }
  }, 900);
});

document.addEventListener("keydown", keyboardEvent => {
  const isTyping = keyboardEvent.target.closest && keyboardEvent.target.closest("input, select, textarea");
  if (isTyping || keyboardEvent.metaKey || keyboardEvent.ctrlKey || keyboardEvent.altKey) return;
  if (keyboardEvent.key === "f" || keyboardEvent.key === "F") { keyboardEvent.preventDefault(); setFullscreen(!state.isFullscreen); }
  else if (keyboardEvent.key === "h" || keyboardEvent.key === "H") { keyboardEvent.preventDefault(); if (!state.obsMode) setUiHidden(!state.uiHidden); }
  else if (keyboardEvent.key === "o" || keyboardEvent.key === "O") { keyboardEvent.preventDefault(); setObsMode(!state.obsMode); }
  else if (keyboardEvent.key === "Escape" && state.obsMode) { keyboardEvent.preventDefault(); setObsMode(false); }
  else if (keyboardEvent.key === "Escape" && state.isFullscreen) { keyboardEvent.preventDefault(); setFullscreen(false); }
  else if (/^[1-9]$/.test(keyboardEvent.key)) {
    const tab = state.tabs[Number(keyboardEvent.key) - 1];
    if (tab) selectTab(tab.id);
  }
});

// ---------------------------------------------------------------- resizable settings column

const SETTINGS_WIDTH_STORAGE_KEY = "avatarOfAmaredon.settingsWidth";
const DEFAULT_SETTINGS_WIDTH = 340;
const MINIMUM_SETTINGS_WIDTH = 280;

function applySettingsWidth(requestedWidth, saveWidth) {
  const maximumWidth = Math.max(MINIMUM_SETTINGS_WIDTH, Math.round(window.innerWidth * 0.5));
  const settingsWidth = Math.round(Math.min(Math.max(requestedWidth, MINIMUM_SETTINGS_WIDTH), maximumWidth));
  document.documentElement.style.setProperty("--settings-width", settingsWidth + "px");
  if (saveWidth) { try { localStorage.setItem(SETTINGS_WIDTH_STORAGE_KEY, String(settingsWidth)); } catch (storageError) { /* ignore */ } }
  return settingsWidth;
}

let currentSettingsWidth = DEFAULT_SETTINGS_WIDTH;
try { currentSettingsWidth = Number(localStorage.getItem(SETTINGS_WIDTH_STORAGE_KEY)) || DEFAULT_SETTINGS_WIDTH; } catch (storageError) { /* ignore */ }
currentSettingsWidth = applySettingsWidth(currentSettingsWidth, false);
window.addEventListener("resize", () => { currentSettingsWidth = applySettingsWidth(currentSettingsWidth, false); });

function setUpColumnResizer(resizer, settingsColumn) {
  let dragStartPointerX = 0;
  let dragStartWidth = 0;
  resizer.addEventListener("pointerdown", pointerEvent => {
    if (pointerEvent.button !== 0) return;
    pointerEvent.preventDefault();
    resizer.setPointerCapture(pointerEvent.pointerId);
    dragStartPointerX = pointerEvent.clientX;
    dragStartWidth = settingsColumn.getBoundingClientRect().width;
    document.body.classList.add("resizing-column");
  });
  resizer.addEventListener("pointermove", pointerEvent => {
    if (!resizer.hasPointerCapture(pointerEvent.pointerId)) return;
    currentSettingsWidth = applySettingsWidth(dragStartWidth + (pointerEvent.clientX - dragStartPointerX), false);
  });
  const finishDragging = pointerEvent => {
    if (!resizer.hasPointerCapture(pointerEvent.pointerId)) return;
    resizer.releasePointerCapture(pointerEvent.pointerId);
    document.body.classList.remove("resizing-column");
    currentSettingsWidth = applySettingsWidth(currentSettingsWidth, true);
  };
  resizer.addEventListener("pointerup", finishDragging);
  resizer.addEventListener("pointercancel", finishDragging);
  resizer.addEventListener("dblclick", () => { currentSettingsWidth = applySettingsWidth(DEFAULT_SETTINGS_WIDTH, true); });
}

// ---------------------------------------------------------------- startup

async function quitApplication() {
  await saveSessionNow();
  try { await callApi("/api/quit", {}); } catch (requestError) { /* ignore */ }
  document.body.replaceChildren(createElement("div", { className: "empty-state", style: "padding-top:120px" }, [
    createElement("p", { text: "Avatar of Amaredon has stopped. You can close this tab." }),
  ]));
}

function startHeartbeat() {
  const banner = element("disconnected-banner");
  setInterval(async () => {
    try { await callApi("/api/heartbeat", {}); banner.style.display = "none"; }
    catch (requestError) { banner.style.display = "block"; }
  }, 20000);
}

element("theme-select").addEventListener("change", changeEvent => {
  state.configuration.theme = applyTheme(changeEvent.target.value);
  scheduleSessionSave();
});
element("toggle-ui-button").addEventListener("click", () => setUiHidden(!state.uiHidden));
element("obs-mode-button").addEventListener("click", () => setObsMode(true));
document.addEventListener("dblclick", doubleClickEvent => {
  if (state.obsMode && doubleClickEvent.target.closest && doubleClickEvent.target.closest(".stage")) setObsMode(false);
});
element("fullscreen-button").addEventListener("click", () => setFullscreen(!state.isFullscreen));
element("quit-button").addEventListener("click", quitApplication);
window.addEventListener("focus", checkVideos);
setUpVoiceControls();

(async function initialize() {
  try {
    const response = await callApi("/api/state");
    state.configuration = response.configuration;
    state.ffmpegFound = response.ffmpegFound;
    state.hasNativeWindow = response.hasNativeWindow;
    state.voiceDevices = response.voice.devices;
    state.voiceStatus = response.voice.status;
    state.configuration.theme = applyTheme(state.configuration.theme);
    renderVoiceControls();
    startListening();
    connectLevelStream();

    state.tabs = (state.configuration.tabs || []).map(savedTab => createTab(savedTab));
    state.selectedTabId = state.configuration.selectedTabId || (state.tabs[0] && state.tabs[0].id) || null;
    renderTabBar();
    renderSelectedTab();
    await Promise.all(state.tabs.map(loadTab));
    callApi("/api/prune-combined", { tabIds: state.tabs.map(tab => tab.id) }).catch(() => { /* not important */ });
    setStatus("");
    startHeartbeat();
  } catch (requestError) {
    setStatus("Could not load: " + requestError.message, true);
  }
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------

def use_private_python_environment():
    """
    Makes the packages in the app's private environment (pywebview, sounddevice, ...) importable.
    Normally Python finds them by itself, but the python.org Python on macOS, when started from inside
    an app bundle, can lose track of the environment and only see its own global packages.
    Adding the environment's folder explicitly works either way.
    """
    version_folder = f"python{sys.version_info.major}.{sys.version_info.minor}"
    private_packages_directory = PYTHON_ENVIRONMENT_DIRECTORY / "lib" / version_folder / "site-packages"
    if not private_packages_directory.is_dir() or str(private_packages_directory) in sys.path:
        return
    import site
    paths_before = list(sys.path)
    site.addsitedir(str(private_packages_directory))
    added_paths = [path for path in sys.path if path not in paths_before]
    # Put the private packages first, so they win over any older global copies.
    sys.path[:] = added_paths + paths_before


def restart_natively_if_running_under_rosetta():
    """
    On Apple Silicon, a Python started in Intel mode (Rosetta) can't load Apple-Silicon-only parts such as
    sounddevice's. If that happens anyway, start this program again, natively.
    """
    if sys.platform != "darwin" or os.environ.get("AMAREDON_RESTARTED_NATIVELY"):
        return
    try:
        translated = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return
    if translated == "1" and os.path.exists("/usr/bin/arch"):
        print("Running in Intel mode (Rosetta); starting again natively.")
        sys.stdout.flush()
        os.environ["AMAREDON_RESTARTED_NATIVELY"] = "1"
        os.execv("/usr/bin/arch", ["/usr/bin/arch", "-arm64", sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]])


def main():
    restart_natively_if_running_under_rosetta()
    use_private_python_environment()
    argument_parser = argparse.ArgumentParser(description="A very small VTuber app: silent and speaking videos, switched by your voice.")
    argument_parser.add_argument("--install", action="store_true", help=f"Create '{APPLICATION_NAME}.app' and open it.")
    argument_parser.add_argument("--install-directory", default="~/Applications", help="Where to put the app (default: ~/Applications).")
    argument_parser.add_argument("--no-open", action="store_true", help="With --install: do not open the app afterwards.")
    argument_parser.add_argument("--browser", action="store_true", help="Use a browser tab instead of the app's own window.")
    argument_parser.add_argument("--no-browser", action="store_true", help="With --browser: start the server without opening a tab.")
    argument_parser.add_argument("--port", type=int, default=0, help=f"Port for the local server (default: {PREFERRED_PORT_NUMBER}, or any free port).")
    parsed_arguments = argument_parser.parse_args()

    if parsed_arguments.install:
        install_application_bundle(parsed_arguments.install_directory, not parsed_arguments.no_open)
    else:
        use_native_window = not (parsed_arguments.browser or parsed_arguments.no_browser)
        run_application(use_native_window, not parsed_arguments.no_browser, parsed_arguments.port)


if __name__ == "__main__":
    main()
