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
   create a key, copy it somewhere for step 10. (OpenRouter or OpenAI keys also work.)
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

9. **Create your user** ("New here? Create a user"): a name and a password.
10. The **setup page** opens. Do the five steps from top to bottom:
    1. Upload your CV (a PDF).
    2. Connect your AI: choose **Z.ai** and paste the key from step 6.
    3. **Open LinkedIn** and sign in once in the Chrome window that opens.
    4. Tick the jobs you want, check your details, **Save**.
    5. Read your answers, then **Run the test**. Nothing is sent.

## Part 4 — every day, by itself (optional, after a good test)

11. **Schedule**: pick a time, click **Activate**, keep the mode on **Prepare** at first.
12. **Home**: turn on **Keep this Mac awake for the daily run** (asks your password once).
13. Leave the Mac plugged in at night with the lid open. Switch the mode to **Live** only when
    the prepared applications look right.

Stuck? Send a screenshot of the screen and the step number.
