import os
import json
import math
import subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# ================= CONFIGURATION =================
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLSK225HpOw8RSpVNyQ_C9wElETWPqKVgN"
CLIP_DURATION = 59
DAILY_SLOTS_IST = [(9, 0), (14, 0), (18, 0)]  # 9:00 AM, 2:00 PM, 6:00 PM IST

DESCRIPTION_TEMPLATE = """Watch the full cotton saree video here: {video_url}

Handcrafted pure cotton sarees — custom-dyed & hand-block printed straight from our manufacturing unit at Bharathi Prints (@bharathiprints).

Subscribe to @bharathiprints for daily cotton saree block printing, custom dyeing process videos, and new collections!

#bharathiprints #cottonsarees #handblockprintcottonsarees #blockprintsarees #purecottonsarees #sarees #handloom #telanganasarees #customdyedsarees #Shorts #YouTubeShorts"""

TAGS = [
    "bharathiprints",
    "cotton sarees",
    "pure cotton sarees",
    "hand block print cotton sarees",
    "block print cotton sarees",
    "handblockprintsarees",
    "blockprintsarees",
    "sarees",
    "customdyedsarees",
    "blockprinting",
    "sareeprinting",
    "telanganasarees",
    "Shorts",
    "YouTubeShorts",
]

MAX_UPLOADS_PER_RUN = 15  # Safe daily batch for GitHub Actions & YouTube channel limits
# =================================================

IST = timezone(timedelta(hours=5, minutes=30))
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
WORK_DIR = Path("workspace_playlist")
SOURCE_FILE = WORK_DIR / "current_source.mp4"
SHORT_FILE = WORK_DIR / "current_short.mp4"
STATE_FILE = Path("playlist_state.json")


def get_youtube_service():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("client_secrets.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w", encoding="utf-8") as token:
            token.write(creds.to_json())

    return build("youtube", "v3", credentials=creds)


def fetch_playlist_videos(playlist_url: str) -> list[dict]:
    print("Fetching playlist items...")
    cmd = [
        "yt-dlp", *(["--cookies", "cookies.txt"] if os.path.exists("cookies.txt") else []),
        "--flat-playlist",
        "--dump-single-json",
        playlist_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    entries = data.get("entries") or []
    videos = []
    for e in entries:
        vid = e.get("id")
        if vid:
            videos.append({
                "id": vid,
                "title": e.get("title") or vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
            })
    print(f"Found {len(videos)} videos in playlist.")
    return videos


def get_duration(file_path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def download_source_video(video: dict, clean_title: str):
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    if SOURCE_FILE.exists():
        SOURCE_FILE.unlink()

    print(f"\nDownloading [{video['id']}] {clean_title}...")
    cmd = [
        "yt-dlp",
        *(["--cookies", "cookies.txt"] if os.path.exists("cookies.txt") else []),
        "--extractor-args", "youtube:player_client=android,web",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", str(SOURCE_FILE),
        video["url"],
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print("yt-dlp stdout:\n", res.stdout)
        print("yt-dlp stderr:\n", res.stderr)
        raise RuntimeError(f"yt-dlp failed for {video['id']} with exit code {res.returncode}")


def slice_single_clip(start_time: int):
    filter_complex = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=20:5[bg];"
        "[0:v]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2[v]"
    )
    cmd = [
        "ffmpeg", "-y",
        "-ss", str(start_time),
        "-t", str(CLIP_DURATION),
        "-i", str(SOURCE_FILE),
        "-filter_complex", filter_complex,
        "-map", "[v]",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        str(SHORT_FILE),
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, check=True)


def generate_schedule_slots(start_from_slot_index: int, count: int) -> list[str]:
    tomorrow = (datetime.now(IST) + timedelta(days=1)).date()
    slots = []
    for i in range(start_from_slot_index, start_from_slot_index + count):
        day_offset = i // len(DAILY_SLOTS_IST)
        hour, minute = DAILY_SLOTS_IST[i % len(DAILY_SLOTS_IST)]
        dt = datetime(
            tomorrow.year, tomorrow.month, tomorrow.day,
            hour, minute, 0, tzinfo=IST
        ) + timedelta(days=day_offset)
        slots.append(dt.isoformat())
    return slots


def load_state() -> dict:
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        state.setdefault("completed_videos", [])
        return state
    return {"uploaded_keys": [], "completed_videos": [], "next_slot_index": 0}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def upload_scheduled_short(youtube, title: str, video_url: str, publish_at_iso: str):
    body = {
        "snippet": {
            "title": title,
            "description": DESCRIPTION_TEMPLATE.format(video_url=video_url),
            "tags": TAGS,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at_iso,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(SHORT_FILE), chunksize=1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    print(f"  Uploading '{title}' -> Scheduled for {publish_at_iso}...")
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"    Progress: {int(status.progress() * 100)}%")

    print(f"  Scheduled! Video ID: {response['id']}")


def main():
    state = load_state()
    uploaded_set = set(state["uploaded_keys"])
    completed_videos = set(state["completed_videos"])
    videos = fetch_playlist_videos(PLAYLIST_URL)

    youtube = get_youtube_service()
    uploads_this_run = 0

    for idx_v, video in enumerate(videos, start=1):
        vid = video["id"]
        if vid in completed_videos:
            continue

        if uploads_this_run >= MAX_UPLOADS_PER_RUN:
            print(f"\nReached {MAX_UPLOADS_PER_RUN} uploads for this run. Resume tomorrow.")
            break

        clean_title = "".join(c for c in video["title"] if c.isalnum() or c in " -_").strip()[:55] or vid
        print(f"\n=== Video {idx_v}/{len(videos)}: {clean_title} ===")

        download_source_video(video, clean_title)
        total_seconds = get_duration(SOURCE_FILE)
        total_parts = math.ceil(total_seconds / CLIP_DURATION)
        all_parts_done = True

        for idx in range(total_parts):
            start_time = idx * CLIP_DURATION
            if total_seconds - start_time < 5:
                break

            clip_key = f"{vid}_part_{idx + 1:03d}"
            if clip_key in uploaded_set:
                continue

            if uploads_this_run >= MAX_UPLOADS_PER_RUN:
                all_parts_done = False
                break

            print(f"  Slicing part {idx + 1}/{total_parts} ({start_time}s) -> current_short.mp4...")
            slice_single_clip(start_time)

            title = f"{clean_title} | Part {idx + 1}/{total_parts} #bharathiprints #Shorts"[:100]
            slot_iso = generate_schedule_slots(state["next_slot_index"], 1)[0]

            try:
                upload_scheduled_short(youtube, title, video["url"], slot_iso)
            except HttpError as e:
                print(f"\nYouTube API stopped upload ({e.resp.status}): {e}")
                print("Progress saved. Re-run after daily quota/channel limit resets.")
                if SHORT_FILE.exists():
                    SHORT_FILE.unlink()
                if SOURCE_FILE.exists():
                    SOURCE_FILE.unlink()
                return

            if SHORT_FILE.exists():
                SHORT_FILE.unlink()

            state["uploaded_keys"].append(clip_key)
            state["next_slot_index"] += 1
            save_state(state)

            uploaded_set.add(clip_key)
            uploads_this_run += 1

        if SOURCE_FILE.exists():
            SOURCE_FILE.unlink()

        if all_parts_done:
            state["completed_videos"].append(vid)
            completed_videos.add(vid)
            save_state(state)

    print(f"\nDone! Completed {len(completed_videos)}/{len(videos)} videos | Total Shorts scheduled: {state['next_slot_index']}")


if __name__ == "__main__":
    main()


