# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `0.1.x` | Yes |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues or pull requests.**

Instead, please report them privately using **GitHub Security Advisories** (`Security` tab -> `Advisories` -> `Report a vulnerability` in this repository) or via the maintainer contact channels at [sarangahlawat.com](https://sarangahlawat.com).

Please include as much detail as possible:

- Description of the vulnerability and potential impact
- Steps to reproduce or minimal proof-of-concept
- Affected file(s), endpoint(s), or configuration flags

You should receive an acknowledgment within **72 hours**, and we aim to assess, patch, and coordinate responsible disclosure promptly.

## Security Design Notes

- **Human-in-the-Loop Gate:** Automated emailing/applying is disabled by default (`AUTO_APPLY_ENABLED=false`, `REQUIRE_EXPLICIT_CONFIRMATION=true`) so no outbound email is sent without explicit approval.
- **Secrets & Personal Data Isolation:** Never commit `.env` or `user_data/` (including credentials JSONs, resumes, and logs).
- **Local Binding by Default:** The FastAPI dashboard binds to `127.0.0.1:8080` by default. If you deploy on a shared host or behind a reverse proxy, place it behind TLS and authentication.
- **Telegram Access Control:** Bot commands and inline callbacks verify `TELEGRAM_CHAT_ID` before executing actions or returning tracked job data.
