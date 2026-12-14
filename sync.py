import json, subprocess

# Add as many stations/playlists as you want here
STATIONS = {
    "88.4": {
        "name": "Station One",
        "playlist_id": "PLebtTzZ3H-x4"  # <-- Your 1st Playlist ID
    },
    "94.2": {
        "name": "Station Two",
        "playlist_id": "PLAKAKMUXfi18"  # <-- Your 2nd Playlist ID
    }
}

output = {}

for freq, info in STATIONS.items():
    url = f"https://youtube.com/playlist?list={info['playlist_id']}"
    cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", url]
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

    output[freq] = {
        "name": info["name"],
        "songs": songs
    }
    print(f"Synced {info['name']} ({freq} FM): {len(songs)} songs.")

with open("playlist.json", "w", encoding="utf-8") as f:
    json.dump(output, f, indent=2)
