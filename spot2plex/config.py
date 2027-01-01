import os


class Config:
    def __init__(self):
        self.torbox_api_key = os.environ["TORBOX_API_KEY"]
        self.prowlarr_url = os.environ.get("PROWLARR_URL", "http://localhost:9696")
        self.prowlarr_api_key = os.environ.get("PROWLARR_API_KEY", "")
        self.music_dir = os.environ.get("MUSIC_DIR", "./Liked")
        self.data_dir = os.environ.get("DATA_DIR", "./data")
        self.quality = os.environ.get("QUALITY", "any")
        self.spotify_client_id = os.environ.get("SPOTIFY_CLIENT_ID", "")
        self.spotify_client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
        self.spotify_redirect_uri = os.environ.get(
            "SPOTIFY_REDIRECT_URI", "http://localhost:5000/callback")
        self.pencari_url = os.environ.get("PENCARI_URL", "")
        self.slskd_url = os.environ.get("SLSKD_URL", "")
        self.import_dir = os.environ.get("IMPORT_DIR", "/import")
