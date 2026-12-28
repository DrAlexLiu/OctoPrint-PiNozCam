"""The shared remote gateway: the board's program (board.py), the plugin's
side of the setup (control.py) and the generated Cloudflare Worker (worker.js,
built from remote_gateway/worker/src by "npm run build"). Pure Python without
OctoPrint imports, so each file also loads by its path. How it works:
remote_gateway/README.md."""
