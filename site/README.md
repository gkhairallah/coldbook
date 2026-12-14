# coldbook.app website

A static site (plain HTML, CSS and a little JavaScript, no build step) served by a
Cloudflare Worker with static assets. Everything served is in `public/`.

```
site/
  wrangler.jsonc     Worker name, assets folder, coldbook.app custom domain
  public/
    index.html       the page
    404.html         not-found page
    site.css         all styles
    site.js          screenshot Light/Dark switch, feature viewer
    _headers         security headers (strict CSP; the only third party is Google Analytics)
    _redirects       /download -> latest GitHub release, /github -> repo
    fonts/           Archivo (self-hosted, SIL Open Font License)
    img/             screenshots from the demo database, og.png
```

## Preview locally

```bash
cd site
python3 -m http.server 8090 -d public     # http://localhost:8090
```

(`_redirects` and `_headers` only apply on Cloudflare; `npx wrangler dev` previews with them.)

## Deploy

**Automatic:** `.github/workflows/site.yml` deploys on every push to main that touches `site/`
(or run it by hand from the Actions tab). It needs the repository secrets `CLOUDFLARE_API_TOKEN`
(Cloudflare's "Edit Cloudflare Workers" token template) and `CLOUDFLARE_ACCOUNT_ID`.

**By hand:** one time, on your own computer (needs Node.js 20+):

1. The domain must be on your Cloudflare account. If you bought coldbook.app through
   Cloudflare Registrar it already is. If you bought it elsewhere, add it in the
   Cloudflare dashboard (Add a domain) and change the nameservers at your registrar
   to the two Cloudflare gives you, then wait until Cloudflare shows it as Active.
2. `cd site && npx wrangler login` (opens a browser to sign in to Cloudflare).

Every deploy after that:

```bash
cd site && npx wrangler deploy
```

Wrangler uploads `public/`, creates the `coldbook-site` Worker, and attaches
`coldbook.app` as a custom domain (DNS record and HTTPS certificate are created for you).

Optional: to make `www.coldbook.app` work, add it as a second custom domain and a
Redirect Rule (Rules → Redirect Rules) from `www.coldbook.app/*` to `https://coldbook.app/${1}`.

## Download button

`/download` redirects to `https://github.com/gkhairallah/coldbook/releases/latest`.
That page exists only once the repository is public and has at least one published
release (for example `v0.5.0` with the zip from `scripts/package.sh` attached).

## Screenshots

Taken from the demo database (made-up Jane Doe / Acme LLC data), light theme, cropped and
converted to WebP at 1800 px wide. Regenerate them with the screenshot script used for
`docs/screenshots`, then crop the side margins (x 300 to 2580 of the 2880 px captures).
Never use screenshots of a real portfolio.
