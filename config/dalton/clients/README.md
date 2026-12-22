# Client build profiles

One JSON per client build, read by the desktop shell (`desktop/`), the Android shell (`mobile/android/`)
and the release scripts. `CLIENT_PROFILE` picks the file.

`everflow.json` leaves the server addresses empty: this repository is public, so the build passes them in
as `CLIENT_FIXED_ORIGIN`, `CLIENT_UPDATE_FEED` and `CLIENT_DOWNLOAD_PAGE`, which win over the file.
A build with a `fixedOrigin` opens that server; one without asks for a server address on first run.

`assets/<profile>/`: `icon` has rounded transparent corners (desktop), `icon-square` is a full tile with the
glyph inside the maskable safe zone (phones), `glyph` is the bare mark in black (menu bar, status icons).
