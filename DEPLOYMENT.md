# Campus Circle rollout

## What is prepared

- The site is installable as a Progressive Web App (PWA), including iPhone Safari's
  **Share → Add to Home Screen** flow.
- The service worker only caches a generic offline screen. It does not cache account
  pages or user data.
- `render.yaml` describes a single-instance Render beta deployment with persistent
  SQLite storage, HTTPS-ready production settings, SMTP/Yoti secrets, and a health
  check. This setup is for a small beta, not a multi-instance launch.
- Production startup now fails closed if production secrets are missing, the default
  development secret is used, or the configured public URL is not HTTPS.

## Deploy a small, invite-only beta

1. Push this project to a private GitHub repository and create a Render Blueprint
   from `render.yaml`. The blueprint uses a paid Starter instance and persistent disk.
2. Before the service can start, set the SMTP credentials, Yoti SDK ID/API key, and
   `BASE_URL` in Render. Set `BASE_URL` to the final HTTPS service or custom domain.
   Register `BASE_URL/agecheck/return` with Yoti if the provider requires an
   allowlisted callback. Set `BETA_EMAILS` to a comma-separated list of invited
   student email addresses. With `BETA_ONLY=1` (the blueprint default), production
   refuses to start without an allowlist and rejects uninvited signups. After beta,
   switch `BETA_ONLY` to `0` to open signup.
3. Keep `DEV=0`. Never use the local development database for the hosted service.
   The hosted SQLite file is stored on the Render disk and the service runs one
   Gunicorn worker; do not scale this configuration horizontally.
4. Verify `/healthz`, sign up with an eligible test student email, check that SMTP
   verification and real Yoti verification work, then test on iPhone Safari and
   Android Chrome. Invite a small group before public promotion.
5. To install on iPhone, open the HTTPS site in Safari, tap **Share**, then **Add to
   Home Screen**. On supported browsers, use the app's install button.

## Release blockers before a public launch or App Store submission

- The app still needs a privacy policy, terms, support contact, and a tested in-app
  account-deletion flow.
- Profile photos currently have no automated content moderation; `photo_allowed()`
  accepts every image. Reporting/admin review alone is not adequate for a public
  user-generated-content service.
- Complete moderation and abuse-response procedures, test age/email verification,
  and review applicable privacy and student-data obligations before inviting the
  public.
- A PWA is not an App Store submission. Once a stable HTTPS domain and beta feedback
  exist, the next iOS step is a Capacitor project pointing at that domain, followed
  by device testing and TestFlight review. Apple Developer enrollment, signing, and
  submission require the account owner's participation; a thin WebView alone may
  not satisfy App Review.

## Native build support

- Set the GitHub repository variable `CAPACITOR_SERVER_URL` to the final HTTPS
  application URL. The native shell refuses insecure HTTP URLs.
- Run the `Nativize Build` workflow manually from the GitHub Actions tab.
- The iOS job builds and smoke-tests a simulator app and uploads
  `Nativized iOS Preview` as an artifact.
