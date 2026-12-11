# Hosting the demo on AWS

You get one EC2 server that runs:

- **The till**: OrderRestro, with two Singapore outlets, an SGD menu with 9% GST, and a day of paid bills. It is at `https://pos-<ip>.sslip.io`.
- **The Xero connector**: the dashboard that reads the till's daily totals and posts journals. It is at `https://xero-<ip>.sslip.io` and has a password.

Both get free HTTPS certificates automatically. You don't need a domain, although you can use your own.

## Launch (about 10 minutes of clicking, then about 15 minutes of waiting)

1. Sign in to the AWS console and set the region (top right) to **Asia Pacific (Singapore) ap-southeast-1**.
2. Go to **EC2 → Launch instance** and fill in:
   - **Name**: `pos-xero-demo`
   - **Image**: Ubuntu Server 24.04 LTS (64-bit x86)
   - **Instance type**: `t3.medium`. Smaller types run out of memory while building the till.
   - **Key pair**: "Proceed without a key pair" is fine. You can connect with EC2 Instance Connect instead.
   - **Network settings → Edit**: create a security group that allows:
     - HTTPS (443) from Anywhere
     - HTTP (80) from Anywhere (needed for the certificate check)
     - SSH (22) from "My IP" (optional, for looking at logs)
   - **Storage**: 30 GiB gp3
   - **Advanced details → User data**: paste the whole of [`bootstrap.sh`](bootstrap.sh).
3. Click **Launch instance**.
4. Wait about 15 minutes. Then open the instance, click **Connect → EC2 Instance Connect → Connect** and run:

   ```bash
   sudo cat /root/poc-credentials.txt
   ```

   That shows both URLs and their logins. If the file isn't there yet, watch the progress with:

   ```bash
   sudo tail -f /var/log/poc-bootstrap.log
   ```

## Demo flow

1. Log in to the till and take a few orders at either outlet. Pay them with cash, card, PayNow (shown as UPI), GrabPay (Wallet) or GrabFood (Other).
2. Open the connector, choose today's date, and look at each outlet's journal and checks.
3. Holland Village is **held** because GrabFood has no Xero account yet. Click **Map**, choose an account, and it is ready to post.
4. Click **Post**. Without Xero keys this is a dry run that shows exactly what would be sent.

## Posting to a real Xero company

Use Xero's free **Demo Company** for the demo.

1. At developer.xero.com, create a new app: **Single organisation**, then **Web apps, portals or online dashboards** (Standard OAuth 2.0, free plan). Set the redirect URL to `https://xero-<ip>.sslip.io/xero/callback`. Copy the Client ID, then click **Generate a secret** and copy it.
2. In the Demo Company, add a **9% tax rate** (**Accounting → Advanced → Tax rates → New tax rate**). The Demo Company is not Singaporean.
3. On the server, update the connector and fill in the keys:

   ```bash
   sudo -u poc git -C /opt/poc/micros-xero-poc pull
   ```

   ```bash
   sudo nano /etc/micros-xero-poc.env
   ```

   Set `XERO_CLIENT_ID`, `XERO_CLIENT_SECRET`, `XERO_REDIRECT_URI=https://xero-<ip>.sslip.io/xero/callback` and `XERO_LIVE=1`. Then restart the connector:

   ```bash
   sudo systemctl restart micros-xero-poc
   ```

4. Open the connector and click **Connect to Xero**. Sign in and choose the **Demo Company**.
5. Click **Check Xero setup**, then **Create missing accounts and tracking** if it lists anything missing.

Posted journals appear in Xero under **Accounting → Manual journals** as drafts. A Xero custom connection (client credentials, paid plan) also works: leave `XERO_REDIRECT_URI` empty.

Optional settings in the same file:
- `XERO_TAX_TYPE=...` forces a specific tax code.
- `XERO_NO_TRACKING=1` posts without the Location tracking category.

## Good to know

- **Cost**: roughly US$40–50 a month while it runs (t3.medium in Singapore, disk and public IP). Check the AWS pricing page for current rates. Stopping the instance stops the server charge, but the disk and IP still cost a few dollars. Terminate the instance when you're done.
- **Stopping and starting changes the IP**, and that changes the sslip.io addresses. Either attach an **Elastic IP** before you share the links, or run `sudo bash /opt/poc/bootstrap.sh` after each start to pick up the new addresses.
- **Your own domain**: set `DOMAIN="demo.example.com"` at the top of `bootstrap.sh` before pasting. Then add DNS A records for `pos.demo.example.com` and `xero.demo.example.com` pointing at the server's IP.
- **Don't click Settings → Updates → "Update now"** in the till. The updater isn't started on purpose, because it would replace this build with the upstream one, which has no accounting feed.
- **Licence**: OrderRestro is AGPL-3.0. Showing it to a prospect is fine. If you later run it as a service for customers, the AGPL requires you to offer them the source, including your changes.
- **Data**: everything on this server is sample data. Don't put real card or customer data on it.

## What runs where

| Part | How it runs | Reachable at |
| --- | --- | --- |
| Postgres, backend, web (OrderRestro) | Docker Compose in `/opt/poc/orderrestro` | `127.0.0.1:1995`, only through Caddy |
| Xero connector | systemd `micros-xero-poc`, code in `/opt/poc/micros-xero-poc` | `127.0.0.1:8000`, only through Caddy |
| Caddy | systemd `caddy`, `/etc/caddy/Caddyfile` | ports 80 and 443 |

Useful commands:

```bash
sudo docker compose -f /opt/poc/orderrestro/docker-compose.yml ps
```

```bash
sudo journalctl -u micros-xero-poc -f
```

```bash
sudo journalctl -u caddy -f
```
