import json, subprocess

PLAYLIST_ID = "PLebtTzZ3H-x4"  # <-- Paste your PL... ID here
URL = f"https://youtube.com/playlist?list={PLAYLIST_ID}"

cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", URL]
raw = subprocess.check_output(cmd, text=True)
data = json.loads(raw)

songs = []
for entry in data.get("entries", []):
    if not entry or not entry.get("id") or not entry.get("duration"):
        continue
    songs.append({
        "id": entry["id"],
        "title": entry.get("title", "Unknown Track"),
        "duration": int(entry["duration"])
    })

with open("playlist.json", "w", encoding="utf-8") as f:
    json.dump({"songs": songs}, f, indent=2)

print(f"Synced {len(songs)} songs.")
