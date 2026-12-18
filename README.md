# StreamPilot

A self-hosted streaming control panel for authorized media sources. It supports:
- YouTube URLs through `yt-dlp` metadata extraction (use only content you own or are licensed to retransmit).
- Direct media URLs and local uploaded media.
- Continuous looping where the input is seekable and FFmpeg supports it.
- RTMP output, SRT output, or both simultaneously.
- Stream-copy mode (`-c copy`) to avoid re-encoding when source and destination formats are compatible.
- Basic admin authentication, persistent PostgreSQL records, Docker deployment, health checks and logs.

> Important: A YouTube watch URL is not itself a media URL. StreamPilot resolves an accessible media URL with yt-dlp. It does not bypass DRM, private-video access, authentication, geo restrictions, or other access controls. You are responsible for rights and platform permissions. Some YouTube formats are separate audio/video streams or are not suitable for looping/stream-copy. Use a compatible combined format or upload an authorized media file.

## Quick start

1. Copy `.env.example` to `.env`.
2. Set a long `ADMIN_PASSWORD` and a unique `SECRET_KEY`.
3. Run:
   ```bash
   docker compose up -d --build
   ```
4. Open `http://YOUR_SERVER_IP:8000`.
5. Sign in with username `admin` and your configured password.
6. Add a source, then create a stream with an RTMP URL, SRT URL, or both.

## RepoCloud / Ubuntu deployment

Use an Ubuntu 24.04 VPS with Docker Engine and the Compose plugin. Upload this repository to GitHub, then deploy the repository using your hosting platform's Docker Compose deployment option.

Open TCP 8000 initially for testing. In production, put the application behind HTTPS using a reverse proxy (Caddy/Nginx) and expose only HTTPS publicly. RTMP/SRT here are outbound destinations; open inbound ports 1935/TCP or 9000/UDP only if you later configure this server to receive streams.

## API

- `GET /api/health`
- `POST /api/login`
- `GET /api/sources`
- `POST /api/sources`
- `DELETE /api/sources/{id}`
- `GET /api/streams`
- `POST /api/streams`
- `POST /api/streams/{id}/stop`
- `DELETE /api/streams/{id}`
- `GET /api/streams/{id}/logs`

Authentication uses a bearer token returned by `/api/login`.

## Notes / limitations

- Stream state is persisted, but OS process handles are not. On container restart, the service marks previously running streams as interrupted; it does not silently restart them because remote URLs and stream keys may have changed.
- `-stream_loop -1` depends on a seekable input. Many remote HTTP sources and some YouTube delivery URLs are not seekable. For reliable looping, upload a local file or use a seekable direct media URL.
- Stream copy preserves encoded quality but does not convert incompatible codecs or containers. No transcoding is performed.
- A failed output can terminate the FFmpeg process. Check stream logs and destination requirements.
- This starter project is a functional MVP, not a hardened multi-tenant SaaS. Add rate limiting, audit logs, secret encryption, CSRF protection if using cookie auth, and a reverse proxy before exposing it publicly.
