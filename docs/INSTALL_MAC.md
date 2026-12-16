# Install Job Apply on your Mac

One page, top to bottom. About 45 minutes, most of it waiting for downloads.
You need: a Mac with an **Apple chip** (Apple menu → About This Mac → "Chip: Apple M…"),
macOS 12 or newer, your Mac password, a LinkedIn account, and an AI key (step 6).

## Part 1 — the tools (Terminal, ~20 min)

Open **Terminal** (press ⌘ Space, type `Terminal`, Enter). Paste each block, press Enter,
wait until it finishes before the next one.

1. **Homebrew** (installs Apple's developer tools too: git and Python). It asks for your Mac
   password — typing shows nothing, that is normal — and may open a window asking to install
   the "Command Line Tools": click Install.
   ```
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
   ```
2. Make Homebrew findable (paste as is):
   ```
   echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile && eval "$(/opt/homebrew/bin/brew shellenv)"
   ```
3. **Node.js, uv and Google Chrome** (skip `google-chrome` if Chrome is already installed):
   ```
   brew install node uv && brew install --cask google-chrome
   ```
4. **pi** (the program that lets the AI use the browser):
   ```
   curl -fsSL https://pi.dev/install.sh | sh
   ```
5. Check — every line must print a path, nothing may say "not found":
   ```
   which git python3 node npx uvx; ls ~/.pi/agent/bin/pi 2>/dev/null || which pi
   ```

Homebrew is the tested way. Tools already installed another way (for example Node.js from
nodejs.org) also work — the app and the daily run look in the same three folders.

## Part 2 — the app (~10 min)

6. **Get an AI key.** Recommended: Z.ai — sign up at <https://z.ai>, open the API keys page,
   create a key, copy it somewhere for step 9. (OpenRouter or OpenAI keys also work.)
7. **Install the app.** Open the `JobApply-…-arm64.dmg` you were sent, drag **JobApply** into
   **Applications**.
8. **First open.** Double-click JobApply in Applications. macOS says it cannot verify the
   developer — click **Done** (or **OK**; never "Move to Trash"). Then: Apple menu → System Settings →
   Privacy & Security → scroll down → **Open Anyway** next to "JobApply was blocked" → enter
   your password → **Open**. Only needed once.
   The first start takes 1–3 minutes (it installs its engine and Python packages) — wait.
   If macOS instead says the app "is damaged", paste this in Terminal, then open it again:
   ```
   xattr -dr com.apple.quarantine /Applications/JobApply.app
   ```

## Part 3 — inside the app (~15 min)

9. **Create your user** ("New here? Create a user"): a name and a password, then follow the
   welcome screens. Upload your CV when asked.
10. **Connections** (left menu):
    - AI: choose **Z.ai (GLM)**, paste the key from step 6. It tests itself; wait for the green check.
    - LinkedIn: **Open LinkedIn** → a Chrome window opens → sign in there once. The status
      turns green by itself. Leave that Chrome window alone afterwards.
11. **Profile**: your name, email, salary number and at least one job search; choose the CV
    to send. Save.
12. **Home**: every row of the list is green, and the "System check" line at the bottom is not
    red (if it is, click **Check again**). Then **Run a test now** — it fills one application and
    submits nothing. Look at the result on **Application Dashboard**.

## Part 4 — every day, by itself (optional, after a good test)

13. **Schedule**: pick a time, click **Activate**, keep the mode on **Prepare** at first.
14. **Home**: turn on **Keep this Mac awake for the daily run** (asks your password once).
15. Leave the Mac plugged in at night with the lid open. Switch the mode to **Live** only when
    the prepared applications look right.

Stuck? Send a screenshot of the screen and the step number.
