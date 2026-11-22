#!/bin/sh
# Build-time only: turn README.md into the site's home page and make the
# images it uses visible to MkDocs. Run from the repository root.
set -eu
REPO=https://github.com/DrAlexLiu/OctoPrint-PiNozCam/blob/master
TREE=https://github.com/DrAlexLiu/OctoPrint-PiNozCam/tree/master
cp README.md docs/index.md
mkdir -p docs/assets
cp -R assets/images docs/assets/
# README links point into docs/; the home page lives inside docs/.
sed -i -e 's#](docs/#](#g' -e 's#href="docs/#href="#g' \
  -e "s#](LICENSE)#]($REPO/LICENSE)#g" -e "s#href=\"LICENSE\"#href=\"$REPO/LICENSE\"#g" \
  -e "s#](THIRD_PARTY_LICENSES/)#]($TREE/THIRD_PARTY_LICENSES)#g" \
  docs/index.md
# Guides link back to ../README.md. Markdown links are resolved from the
# source file (docs/assets/), raw <img src="../assets/"> from the page URL
# (/camera/ -> /assets/), so only the Markdown form is rewritten.
sed -i -e 's#\.\./README\.md#index.md#g' -e 's#](\.\./assets/#](assets/#g' docs/*.md
