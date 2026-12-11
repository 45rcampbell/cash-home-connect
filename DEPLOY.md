# Deployment Guide

The app is a single FastAPI service (`main.py`) + SQLite file. Deploying = put this on a server with HTTPS.

## 1. Prepare the server
- Any VPS works (Hetzner/DigitalOcean/Railway/Fly.io, ~$5–10/mo).
- Install Python 3.10+.
- Copy this folder to the server.

## 2. Set environment variables
Copy `.env.example` → filled-in values. Required for production:
- `ADMIN_PASSWORD` — **must be changed from the default**
- `SITE_URL` / `BASE_URL` — your domain (used in emails + Stripe redirects)
- `RESEND_API_KEY` or SMTP creds — so notifications actually send
- `STRIPE_SECRET_KEY` + `STRIPE_WEBHOOK_SECRET` — turns payment into real charges
  - In the Stripe dashboard: add a webhook endpoint pointing at `https://yourdomain.com/stripe/webhook`,
    listening for `checkout.session.completed`, and copy its signing secret.

## 3. Run it behind nginx (HTTPS required for Stripe redirects)
```nginx
server {
    listen 443 ssl;
    server_name yourdomain.com;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;   # trust https for Stripe
    }
}
```

## 4. Start the app
```bash
cd my_app
uvicorn main:app --host 0.0.0.0 --port 8000
# or for a permanent service, use systemd / pm2 / whatever your host uses
```

## Post-launch checklist
- [ ] `ADMIN_PASSWORD` changed to something strong
- [ ] HTTPS working (Stripe Checkout requires it)
- [ ] Test the full loop: register buyer → admin verifies → pay $100 via Stripe → webhook activates Pro → receipt email arrives
- [ ] Close a test deal as admin; confirm both emails send and revenue shows on /admin
- [ ] Demo seed data removed once real listings come in (it only seeds when DB is empty)
