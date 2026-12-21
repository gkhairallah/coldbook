# Getting started with Coldbook

Coldbook is a private dashboard for your crypto that runs only on your own computer, a Mac or a
Windows PC. It reads your Ledger accounts from their public keys (it can never move funds from them) and,
if you want, your Coinbase account. Nothing is uploaded anywhere: the app listens on `127.0.0.1` only,
your data stays in the app's `data/` folder, and your keys go in the macOS Keychain (on Windows, Windows
Credential Manager).

It starts empty. Nothing from whoever sent you this copy is included.

## 1. Install (one double-click, about 5 minutes)

You need macOS 11 or later, or Windows 10 or 11, and an internet connection for the first install.
**No administrator password is needed.** Everything installs into your own user folder.

### On a Mac

1. **Unzip** the zip (double-click it). You get a **Coldbook** folder.
2. **Double-click `Install Coldbook.command`** in that folder. A Terminal window opens and the installer
   does the rest.

**The first time, macOS blocks the installer** because it was downloaded and isn't from the App Store.
This is the one prompt you have to deal with yourself:

- **macOS 15 (Sequoia) or later:** you see *"Install Coldbook.command" Not Opened*. Click **Done**, open
  **System Settings → Privacy & Security**, scroll down to *"Install Coldbook.command" was blocked*, and
  click **Open Anyway**. Then confirm with **Open Anyway** and your Mac password or Touch ID.
- **macOS 14 or earlier:** right-click (or Control-click) the file, choose **Open**, then click **Open**.
- **Or skip the prompt entirely:** open **Terminal**, type `bash ` (with a space after it), drag
  `Install Coldbook.command` into the Terminal window, and press Return.

After that the installer clears the "downloaded from the internet" flag on the whole folder, so nothing
else gets blocked.

### On Windows

1. **Extract** the zip: right-click it → **Extract All…** → **Extract**. (Running the installer from inside
   the zip without extracting doesn't work; it will tell you so.)
2. **Double-click `Install Coldbook.cmd`** in the extracted folder. A window opens and the installer does
   the rest.

**The first time, Windows may warn you** because the file was downloaded:

- **"Windows protected your PC"** (SmartScreen): click **More info**, then **Run anyway**.
- **"Open File – Security Warning"**: click **Run**.

You don't need to change PowerShell's script policy: the installer runs its own script with
`-ExecutionPolicy Bypass` for that one script only and changes nothing on your PC. (On a work PC whose
administrator has locked the policy, it can still be refused; see [Troubleshooting](#troubleshooting).)

### What the installer does

It shows a ✓ line for each step and explains anything it asks:

1. **Where the app lives.** If the folder is in Downloads, on the Desktop, in Documents or in OneDrive, it
   offers to put it in your home folder (`~/Coldbook`, or `C:\Users\<you>\Coldbook`). The icon points to
   that folder, and the database doesn't like being synced by iCloud or OneDrive while it's open. If
   Coldbook is already installed somewhere, it offers to **update that copy** instead.
2. **Clears the "downloaded" flag** on the app's files.
3. **Installs `uv`** if it's missing (the official installer from astral.sh, into your user folder). uv then
   installs the right Python and the app's libraries. The first time downloads about 60 MB.
4. **Removes the old "Coldbook" icon, shortcuts and login item** if an earlier version left them.
   Your data, keys and password carry over.
5. **Creates the app icon.**
   - Mac: **Coldbook** in **Applications** (or `~/Applications` if you can't write to Applications). It asks
     whether to add it to the **Dock**.
   - Windows: **Coldbook** in the **Start menu**, and on the **desktop** if you say yes. Right-click it in
     the Start menu to **Pin to taskbar**.
6. **Asks whether to start Coldbook when you log in.** Say yes if you use recurring buys, so they run on
   time even when the app window isn't open. You can change this later by running the installer again
   with `--autostart` / `--no-autostart` (Windows: `-Autostart` / `-NoAutostart`).
7. **Asks whether you also want Coldbook on your phone** (optional, default no). Say yes and it helps you
   install and sign in to [Tailscale](https://tailscale.com/download), shares Coldbook privately on your
   tailnet, and tells you what to do on your iPhone or Android phone. Skip it now and turn it on later in
   **Settings → Plugins → Phone access**. Flags: `--phone` / `--no-phone` (Windows: `-Phone` / `-NoPhone`).
8. **Opens Coldbook** in its own window.

**Running the installer again is always safe.** It never touches `data/`, your keys or your password, and it
is also how you update (see [Updating](#updating-to-a-new-version)).

To remove the app icon, shortcuts and login item (but keep the folder and your data), run
`scripts/install.sh --uninstall` in Terminal, or `"Install Coldbook.cmd" -Uninstall` on Windows.

## 2. First run: password and passkey

The first time, the app asks you to **create a password** (12 characters or more) and shows a one-time
**recovery code**: print it or save it in your password manager. You can then add a **passkey** so
**Touch ID** (Mac) or **Windows Hello** (face, fingerprint or PIN) unlocks the app. Auto-lock, passkeys and
the recovery code are in **Settings → Security**.

Forgot the password? On the lock screen choose **Forgot password?** (passkey or recovery code), or as a
last resort run `scripts/reset_login.sh` in Terminal (double-click `scripts\reset_login.cmd` on Windows),
which clears only the login and keeps your data.

## 3. Using it day to day

- Open **Coldbook** from the Dock, Applications or the Start menu. It starts the server if needed and opens
  the dashboard in its own window (Chrome, Brave or Edge in app mode, a tab in Zen, otherwise your default
  browser). You can also browse to **http://localhost:8787**.
- To stop the server, use **Settings → Sync and data → Stop server**. The icon starts it again.
- Where things are on Windows: keys are in **Credential Manager → Windows Credentials** (entries named
  `coldbook`), and passkeys are in **Settings → Accounts → Passkeys**. Copilot Money has no Windows app,
  so the Net worth import from it isn't offered on Windows.
- **Keys from before the rename:** earlier versions saved keys under the name `crypto-dashboard` in the
  Keychain or Credential Manager. Coldbook copies them to `coldbook` the first time it starts and leaves
  the old entries in place, so an older version still works. Once you're happy, you can delete the old
  `crypto-dashboard` entries in Keychain Access or Credential Manager.

<details>
<summary>Running it by hand instead (developers)</summary>

```bash
uv sync
scripts/run.sh            # Windows: scripts\run.cmd
```
Then open http://localhost:8787. `Ctrl+C` stops it. The pieces the installer uses on their own:
`scripts/make_app.sh [folder]` (Mac app icon), `scripts/install_launchd.sh` (Mac login item),
`scripts\make_shortcut.cmd` and `scripts\install_autostart.cmd [-Remove]` (Windows). The app name and
system ids they use are in `scripts/app.conf`.
</details>

## 4. Add your accounts

After the password and the disclaimer, a new install opens the **setup guide**. Tick what you want to track and
it takes you through each part. You can skip any step, stop, and carry on later from Home or
**Help → Getting started**, where the **guided tour** of every page is too.

To add something yourself instead, open **Settings** (the sliders icon at the top right).

### Ledger (or any hardware wallet)
Under **Ledger**, click **Add account** and paste the account's public key or address:

| Coin | What to paste | Where to find it in Ledger Live |
|---|---|---|
| Bitcoin, Litecoin | The account's **xpub** (or the whole `js:2:…` id) | Accounts → the account → ⋯ → **Edit account** → **Advanced** |
| Ethereum | Your `0x…` address | Accounts → the account → **Receive** |
| Solana | Your Solana address | Accounts → the account → **Receive** |
| XRP | Your `r…` address | Accounts → the account → **Receive** |

The Bitcoin account type (Native SegWit, Taproot, SegWit, Legacy) is detected automatically. Add one
entry per account. After the first sync, check that the first receive address shown for each account
matches the one Ledger Live shows.

**Never paste a recovery phrase or a private key (`xprv`).** The app rejects them, and it never needs them.

### Coinbase (optional, read-only)
1. On **coinbase.com**, open your profile menu (top right) → **Settings** → **API** → **New API key**.
2. Give it **View** permission only.
3. Open **Advanced settings** and change the signature algorithm to **ECDSA**. This is the one step that
   matters: the default, Ed25519, is rejected by the Coinbase APIs the app uses, and Settings will refuse it.
4. Copy both values into **Settings → Coinbase**:
   - **API key name**: looks like `organizations/…/apiKeys/…`
   - **Private key**: starts with `-----BEGIN EC PRIVATE KEY-----`

Keys are saved to the macOS Keychain (Windows Credential Manager on Windows). Settings can replace or
remove them but will never show them again.

Buying, recurring buys, and sending from Coinbase use separate keys with Trade or Transfer permission.
Only add those if you want those features, and use a fresh key for each.

### Sync
Click **Sync now**. The first Bitcoin sync can take a few minutes because the public block explorer
limits how fast it can be queried. After that, **Settings → Sync and data** sets how often it refreshes.

## 5. Backups and starting over

- **Settings → Sync and data → Danger zone → Download backup** saves a copy of everything the app stores.
  It asks for your password or passkey first.
- **Automatic backups** (same place) saves a copy to `data/backups/` once a week and keeps the last eight.
- **Reset database** erases everything (after saving a backup to `data/backups/`) but keeps your password.
  Tick the box to also remove your keys from the Keychain (or Credential Manager) and the app's password
  and passkeys.
- To restore a backup: stop the server, copy the backup file over `data/crypto.db`, delete
  `data/crypto.db-wal` and `data/crypto.db-shm` if they exist, then start the app again.

## 6. Help and updates

- Click the **?** button at the top of the dashboard for **Help**: how each part of the app works, and
  **What's New** in each release. A dot on the button means there's a release you haven't looked at yet.
- The version and build number are shown at the top of the Help page.

### Updating to a new version

Once a day the app asks GitHub for the latest version number (nothing about you or your data is sent). When
there's a newer one, the dashboard shows a notice with **Update now**: Coldbook downloads the release, checks it,
backs up your database, swaps its files and restarts, and goes back to the old version if the new one doesn't
start. You can turn the check off in **Settings → Sync and data → Updates**. Nothing is installed until you ask.

**By hand** (versions before 0.17.0, or if Update now can't be used):

You don't copy any files by hand. The new download unzips into its own folder (its name changes with each
release), and its installer copies the new version into the folder you already use.

1. Unzip the new version (on Windows, **Extract All**) anywhere, for example in Downloads. Don't unzip it
   into your current Coldbook folder.
2. Double-click **Install Coldbook** in the **new** folder. It finds your current copy through the app icon
   it made (Mac: **Coldbook** in Applications; Windows: the Start menu shortcut), or in `~/Coldbook`, and
   asks **"Update that copy with this version?"**. Say yes: it waits for a running sync to finish, stops the
   server, copies the new files over your copy (never `data/`, `.env` or your keys), updates the libraries
   and opens the app again from your current folder.
3. Delete the folder you just unzipped. **Help → What's New** lists what changed.

When it finds your current copy, the installer doesn't offer to move the new folder out of Downloads or the
Desktop; that question is only for a first install. If you answer **no** to the update question, the new
folder is installed as a second, separate copy with its own empty data, and the app icon then points to it.
To go back, run the installer in your original folder.

This also works when updating from a version that was still called **Crypto Portfolio**: the installer
finds it through its old icon or shortcut, or in `~/Crypto Portfolio`.

## Troubleshooting

- **The installer stops with a red ✗**: the line under it says what to do. Running it again after fixing
  that is safe.
- **"Coldbook didn't start"**: the details are in `data/server.log` and `data/app.log` (Mac), or
  `data\server-err.log`, `data\app.log` and `data\launcher.log` (Windows). Running the installer again
  fixes most causes (a missing uv or libraries).
- **Mac: double-clicking the installer does nothing, or says it can't be opened**: use the Terminal way:
  type `bash `, drag the file in, press Return.
- **Windows: "running scripts is disabled on this system"**: your PC's administrator has locked
  PowerShell's script policy, which overrides the installer's one-time bypass. Ask them to allow it, or
  install by hand: `uv sync`, then `scripts\run.cmd`.
- **Windows Firewall asks about Python**: you can click **Cancel**. The app only listens on this PC and
  needs no incoming connections.
- **Port 8787 is already in use**: copy `.env.example` to `.env`, set another `PORT`, then run the
  installer again.
- **Privacy**: blockchain lookups go to mempool.space by default, which sees which addresses are looked
  up. **Settings → Sync and data** can point it at your own node instead.
