# Security notes

## Seller API token rotation required

The repository previously contained a populated `.env` with a seller API token. Treat that token as compromised even though the local `.env` file has been removed. The owner must immediately generate a new high-entropy token, update `SELLER_API_TOKEN` in the deployment secret store, restart/redeploy SellerPilot, and invalidate the old token wherever it may have been configured. Do not send either token in chat or commit it to the repository.

Generate a replacement locally with:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Only `.env.example` belongs in the repository. Keep actual `.env` files in local secret storage and out of source control.
