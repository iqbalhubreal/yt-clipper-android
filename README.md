# YT Clipper (Android)

Standalone Android app built on Serverkit's Kotlin + Chaquopy + FFmpegKit engine with the Python clipper merged directly into the APK. No server list, no adding servers, and no picking folders.

## Features
- Opens directly into the **YT Clipper** UI running on a private `127.0.0.1` local server.
- Three download modes:
  - **Cut, then download** (default) — fetches only requested clip time ranges to save data.
  - **Download, then cut** — downloads the full video once, then cuts every clip cleanly.
  - **Download full** — downloads the entire video as MP4 without typing timestamps.
- Default **H.265 / HEVC** encoding (automatic H.264 fallback via Android MediaCodec if HEVC isn't available).
- Bundled `yt-dlp` and `yt-dlp-ejs` in `app/src/main/python/clipper/vendor/`.
- Finished results are kept in app storage for 24 hours, then deleted.
- Foreground service keeps downloads and encoding running with the screen off.
- Native `DownloadManager` integration for saving finished MP4/ZIP files, plus optional Netscape `cookies.txt` upload stored in app-private storage.

## Build
Open in Android Studio, or run `gradle assembleDebug` (Gradle 8.9, JDK 17, Python 3 for Chaquopy).
The Gradle wrapper jar is not included; run `gradle wrapper` once to create it.

Optional release signing uses `SERVERKIT_KEYSTORE`, `SERVERKIT_KEYSTORE_PASSWORD`, `SERVERKIT_KEY_ALIAS`, and `SERVERKIT_KEY_PASSWORD`.

## Note on QuickJS
Recent `yt-dlp` versions may require a JavaScript runtime (such as QuickJS `libqjs.so`) for some YouTube signature challenges. Add `libqjs.so` to your native libraries (`jniLibs`) if you hit JS challenge errors on specific videos.
