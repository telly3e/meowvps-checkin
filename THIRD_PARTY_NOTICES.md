# Third-party notices

## Sophomoresty/turnstile-bypass

- Project: <https://github.com/Sophomoresty/turnstile-bypass>
- Pinned commit used while preparing this change: `abff97cb5345bcff0609472e5b2b789f1f9a9e18`
- License: MIT (full text in `LICENSES-turnstile-bypass-MIT.txt`)
- Copyright: Copyright (c) 2026 Sophomoresty

The following parts were adapted from that project:

1. `turnstilePatch/manifest.json` and `turnstilePatch/script.js` are vendored from `assets/turnstilePatch/` at the pinned commit (version 2.2.0). They are limited to `challenges.cloudflare.com` and restore realistic `MouseEvent`/`PointerEvent` screen coordinates under CDP-driven Chrome, where Chromium otherwise reports `screenX == clientX` and `screenY == clientY`.
2. The automatic click sequence in `meowvps_browser_login.py` (`read_token`, iframe/widget rectangle lookup, human-like pointer move and `Input.dispatchMouseEvent` click, repeated while no token is issued) is a Python/DrissionPage adaptation of the approach in `scripts/solve_turnstile.py` and `scripts/solve_agent_browser.py`.
3. The choice to drive a real headed Chrome with DrissionPage rather than a headless HTTP client follows the reviewed project's default install lane.

Changes made for MeowVPS:

- The helper does not call the generic `solve.py` CLI. It drives the actual `https://meowvps.com/account/?view=login` page so the site's own Turnstile render options (`sitekey`, `action: "login"`, `execution: "execute"`) and real login submission are used.
- It reads credentials from environment variables, fills the real login form with DrissionPage input events, observes the site's `/auth/login/local` fetch response, and logs no credentials or tokens.
- It converts Chromium cookies to a curl Netscape cookie jar containing only the target host and subdomains, with mode 0600 atomic writes.
- It can start a private Xvfb automatically on a headless Linux VPS and clean up both browser and virtual display afterwards.

The upstream repository was reviewed at the pinned commit. Its generic documentation mentions optional paid lanes and other capabilities that are not bundled here; only the MIT-licensed DrissionPage click logic and the two small extension files above are reused.

## DrissionPage

- Project: <https://github.com/g1879/DrissionPage>
- Installed as an external Python dependency, not vendored: `DrissionPage==4.1.1.4`
- Wheel inspected while developing: `drissionpage-4.1.1.4-py3-none-any.whl`, SHA-256 `d1d066e732031c16b00bdc88a2f450e8400da46362597a23c8c6144e4cbb768d`
- The browser automation library is used under its own license; see the package metadata and upstream repository for terms.

## Turnstile

MeowVPS itself selects Cloudflare Turnstile for its login form. This repository does not include or claim any Cloudflare private key, solver service, token-signing secret, or challenge bypass that works without executing the site's browser code. `turnstile` and `Cloudflare` are trademarks of Cloudflare, Inc.
