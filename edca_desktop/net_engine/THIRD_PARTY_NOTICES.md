# Third-Party Notices

This directory integrates open-source networking components from Tailscale under the BSD-3-Clause license.

## Tailscale (`tailscale.com/tsnet`)

- Source: https://github.com/tailscale/tailscale
- Embedded library docs: https://tailscale.com/docs/features/tsnet
- License: BSD 3-Clause License (Copyright (c) 2020 Tailscale Inc & AUTHORS)
- Usage in EDCA Phase 1: Embedded userspace network engine (`tsnet.Server`) for Windows helper (`edca-tsnet`) and Android native bridge (`edcatsnet.aar`), with configurable `ControlURL` reserved for future self-hosted coordination servers (e.g., Headscale).
- Closed-source / hosted components note: Official Tailscale SaaS coordination server and official Windows GUI are NOT copied or bundled. Phase 1 uses isolated prototype endpoints only and does not expose EDCA's real memory database or `127.0.0.1:47821`.
