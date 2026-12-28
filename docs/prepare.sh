#!/bin/sh
# Build-time only: make build/docs-src, the folder MkDocs builds the site
# from. Run from the repository root. docs/ itself is not changed.
set -eu
REPO=https://github.com/DrAlexLiu/OctoPrint-PiNozCam/blob/master
OUT=build/docs-src
# The folders in docs/ that belong to the site. A new one gets its name here
# and its section in mkdocs.yml.
FOLDERS="octoprint maintainers"

rm -rf "$OUT"
mkdir -p "$OUT/assets"
cp docs/*.md "$OUT/"
for folder in $FOLDERS; do cp -R "docs/$folder" "$OUT/"; done
cp -R assets/images "$OUT/assets/"

# The pages are written for GitHub. On the site README.md is the home page
# (index.md), the pictures are in assets/, and every other file of the
# repository is a link to GitHub. An <img src="../assets/..."> stays as it is:
# the browser resolves it from the page's address (/camera/ -> /assets/).
sed -e 's#](docs/#](#g' -e 's#href="docs/#href="#g' \
    -e "s#](LICENSE)#]($REPO/LICENSE)#g" \
    -e "s#href=\"LICENSE\"#href=\"$REPO/LICENSE\"#g" \
    -e "s#](THIRD_PARTY_LICENSES/)#]($REPO/THIRD_PARTY_LICENSES)#g" \
    -e "s#](THIRD_PARTY_LICENSES/#]($REPO/THIRD_PARTY_LICENSES/#g" \
    README.md > "$OUT/index.md"

# rewrite <page> <path from the page to the root, for sed> <path to docs/>
rewrite() {
  sed -e "s#](${2}README\.md#](${3}index.md#g" \
      -e "s#](${2}assets/#](${3}assets/#g" \
      -e "s#](${2}#](${REPO}/#g" "$1" > "$OUT/${1#docs/}"
}
for page in docs/*.md; do rewrite "$page" '\.\./' ''; done
for folder in $FOLDERS; do
  for page in "docs/$folder"/*.md; do rewrite "$page" '\.\./\.\./' '../'; done
done

# A link to a file that this repository does not have is dead on GitHub too.
# Read the Docs builds on: a published tag cannot be repaired.
grep -rhoE "\]\($REPO/[^)#]+" "$OUT" | sort -u | while read -r link; do
  file=${link#*"$REPO"/}
  [ -e "$file" ] && continue
  echo "docs: link to a file that is not here: $file" >&2
  [ -n "${READTHEDOCS:-}" ] || exit 1
done

# The old addresses of pages that moved. Lines are added here, never removed.
moved() {  # moved <old page> <new page>
  mkdir -p "$OUT/$1"
  cat > "$OUT/$1/index.html" <<EOF_PAGE
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>This page has moved</title>
<meta name="robots" content="noindex">
<script>location.replace("../$2/" + location.hash)</script>
<meta http-equiv="refresh" content="0; url=../$2/">
<p>This page has moved to <a href="../$2/">$2</a>.</p>
</html>
EOF_PAGE
}
moved a733-ci maintainers/a733-ci
moved macos-runtime maintainers/macos-runtime
moved releasing maintainers/releasing
moved runtime-ci maintainers/runtime-ci
moved runtime-install-pipeline maintainers/runtime-install-pipeline
moved runtime-release maintainers/releasing
