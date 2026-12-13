# Ukiyo GPU for ComfyUI

Rent a Ukiyo GPU from inside ComfyUI and run the open workflow on it. Results are saved to your normal ComfyUI output folder.

Version 0.1.1. Tested on macOS with ComfyUI 0.48.0. Guide: https://docs.u-kiyo.ai/guides/comfyui

## What it does

A "Ukiyo GPU" panel in the ComfyUI sidebar lets you:

- create a Ukiyo account or use the login you already have in `~/.ukiyo/credentials.json`;
- see your balance and add funds by card;
- start a GPU session with a spending cap you choose;
- press **Run on Ukiyo** to run the open workflow on the rented GPU;
- see each run's phase and elapsed time, and its images or video when it finishes;
- stop the session and see the final charge.

One session is one rental. Every run in a session reuses the same GPU, so models download once per session.

The normal **Run** button is unchanged. It still runs on your own computer and never causes a charge.

## Install

From ComfyUI Manager: open **Custom Nodes Manager**, search **Ukiyo GPU**, press **Install** and restart ComfyUI.

By hand:

1. Copy this folder into `ComfyUI/custom_nodes/` (or `git clone https://github.com/ukiyocompute/ukiyo-comfyui` there).
2. Restart ComfyUI.

Then open the "Ukiyo GPU" tab in the sidebar.

Nothing is installed into your Python environment. The extension uses only what ComfyUI already ships with, plus the `ssh` program that comes with macOS.

## Billing

- You are billed for the time the GPU is active, at the hourly price shown in the panel, until the session ends. That includes setup (about 80 seconds in testing), model downloads, model uploads from your computer and custom node installation.
- Data moved to and from the GPU (model downloads, model uploads and results) is charged by volume on top of the hourly price, so a session with large downloads costs more than its time alone. These charges count toward the cap.
- You set a cap in dollars before each session starts. Ukiyo enforces the cap on its own servers and ends the session before the cap is passed, even if your computer is off or ComfyUI has crashed. You are never charged more than the cap. The panel shows the longest the cap can last; the session may end sooner because Ukiyo keeps a safety reserve.
- The session also stops when you press **Stop session**, when it has been idle for the number of minutes you chose (10 by default), and when ComfyUI shuts down normally.
- The panel shows "Final charge" only after Ukiyo has confirmed the amount, which can take several minutes after the session ends.
- Adding funds by card has a $5.00 minimum. Payment happens on Stripe's page in a new tab.
- If ComfyUI is restarted while a session is live, the panel offers **Reconnect** or **Stop**.

## What is supported

- Workflows built from ComfyUI's core nodes and from custom node packs installed in your ComfyUI.
- Custom node packs: the packs your workflow uses are copied from your `custom_nodes` folder to the rented GPU, their `requirements.txt` and `install.py` are run there, and ComfyUI on the GPU is restarted to load them. This happens once per session for each pack, and again if you change the pack's files.
- Models that the workflow links to on `https://huggingface.co/`. ComfyUI's official templates carry these links. The models are downloaded on the rented GPU; you type nothing.
- Models on your computer: a model with no usable Hugging Face link is uploaded from your models folder, once per session. The panel tells you the size and asks before the upload starts. Upload speed depends on your connection, and upload time is billed.
- Image inputs: files named by image-loading nodes are uploaded from your input folder.
- Outputs: every file the run produces (images, video, other files) is saved to your output folder. Existing files are never overwritten.
- Any image count, batch size, resolution or step count the GPU can handle.

## What is not supported in this release

- Partner API nodes.
- Gated Hugging Face models that need a token.
- A custom node pack that needs another pack your workflow does not use, or software that `pip` cannot install.
- Starting custom nodes while another run is under way: run the workflow again when the first has finished.
- Per-step progress bars and live previews.
- Funding with USDC from the panel.
- Signing in by pasting a token or through Telegram in the panel.
- Automatic GPU recommendation.
- Windows and Linux (not tested).

A workflow that cannot run is refused when you press **Run on Ukiyo**, before anything is downloaded or run, with a message that names the node or file. This check happens after the session has started, so the session time up to that point is billed. A gated model is only discovered when its download fails. A custom node that the GPU cannot load is reported by name after its pack has been installed; the session stays up.

These safety limits also apply: models downloaded from Hugging Face above 40 GB in total are refused, uploads that do not fit on the GPU's disk are refused (the disk is 50 GB), a workflow whose prompt is above 1 MiB is refused, and an output file is not downloaded if your disk has no room for it.

## What leaves your computer

- To the Ukiyo API (`https://pay.u-kiyo.ai`): your Ukiyo login token, and requests to read your balance, list GPUs, start, check and stop the rental, and create a card top-up link. If you create an account in the panel: your acceptance of the Terms and the spending limit you set.
- To the rented GPU, over an encrypted SSH connection: the workflow you run, the image files it names, the custom node packs it uses, the model files that have no download link, and fixed setup scripts.
- Left out of every custom node pack that is copied: `.git`, caches, virtual environments and `node_modules`; `.env` files of every kind; private keys and certificates (`.pem`, `.key`, `.crt`, `id_rsa` and similar, and any file that starts with a private key); and files or folders whose names mark them as credentials, secrets, passwords, tokens, API keys, authentication, logins, cookies or sessions. Links are not followed. The check goes by file and folder names, so it cannot recognise a login stored under an ordinary name: if a pack keeps one that way, remove it before you run. If a left-out file was needed, the panel names the node that failed and lists files that stayed behind (up to 20 per pack; a very long list is cut short).
- To Hugging Face, from the rented GPU only: downloads of the models your workflow links to.

Your Ukiyo login token is never sent to the rented GPU. Nothing else on your computer is read or sent.

## Files it keeps

All in `~/.ukiyo/`, readable only by you:

- `credentials.json`: your Ukiyo login, shared with the Ukiyo command-line tool.
- `comfyui-session.json`: the live session, so it can be found again after a restart. Removed when the session has settled.
- `comfyui-signup.json`: present only while an account is being created.
- `known_hosts`: the identities of GPUs you have connected to.

## Uninstall

1. Stop any live session from the panel and wait until it shows the final charge.
2. Delete this folder from `ComfyUI/custom_nodes/` and restart ComfyUI.

Your Ukiyo account, balance and `~/.ukiyo/credentials.json` are kept. Delete `~/.ukiyo/` yourself if you no longer use any Ukiyo tool.

## License

MIT. See `LICENSE`.
