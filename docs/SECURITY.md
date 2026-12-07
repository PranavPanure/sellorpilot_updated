## Secrets Rotation Checklist & Procedures

When deploying or rotating credentials, rotate the following secrets systematically across your secret vault and deployment environment:

| Secret | Service / Usage | How to Rotate |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | Default Gemini LLM API access | Create a replacement key in Google AI Studio, update the local environment or secret manager, and revoke the previous key. |
| `ANTHROPIC_API_KEY` | Claude LLM API access | Generate a new key in the Anthropic Console (`console.anthropic.com`), update environment, and revoke the previous key. |
| `META_APP_SECRET` | Instagram / WhatsApp webhook HMAC-SHA256 signature verification | Reset the App Secret in Meta App Dashboard > App Settings > Basic. Update `META_APP_SECRET` and restart services. |
| `META_WEBHOOK_VERIFY_TOKEN` | Meta Webhook hub challenge handshake | Generate a fresh token (`secrets.token_urlsafe(32)`), update `META_WEBHOOK_VERIFY_TOKEN`, and verify webhook in Meta dashboard. |
| `RAZORPAY_KEY_ID` & `RAZORPAY_KEY_SECRET` | Payment links & order payments | Generate new API keys in Razorpay Dashboard > Settings > API Keys. Revoke old keys after transitioning. |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay webhook signature verification | Update webhook secret in Razorpay Dashboard > Webhooks, and update `RAZORPAY_WEBHOOK_SECRET` in deployment vault. |
| `TENANT_ENCRYPTION_KEY` | Encrypted tenant credentials in database | Generate new Fernet key (`Fernet.generate_key()`). Re-encrypt existing tenant records before rotating. |
| `PII_ENCRYPTION_KEY` | Customer PII column encryption (phone, name, address) | Generate new Fernet key (`Fernet.generate_key()`). Run a migration script to decrypt with old key and re-encrypt with new key. |
| `PLATFORM_ADMIN_TOKEN` | Platform-wide admin API authorization | Generate high-entropy string (`secrets.token_urlsafe(48)`), update environment, and restart services. |
| `SELLER_API_TOKEN` | Store seller API authentication | Generate high-entropy string (`secrets.token_urlsafe(48)`), update environment, and restart services. |

To generate secure cryptographic keys:
```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Only `.env.example` belongs in the repository. Keep actual `.env` files in local secret storage and out of source control.
