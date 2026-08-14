#!/usr/bin/env bash

# Tests win11-desktop-setup.sh against a fake gsettings backend.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/win11-desktop-test.XXXXXX")
SCRIPT="${REPO_DIR}/win11-desktop-setup.sh"

cleanup() {
  rm -rf "${WORK_DIR}"
}
trap cleanup EXIT

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

mkdir -p "${WORK_DIR}/bin" "${WORK_DIR}/db"

cat > "${WORK_DIR}/bin/gsettings" <<EOF
#!/usr/bin/env bash
DB="${WORK_DIR}/db"
case \${1:-} in
  list-schemas)
    printf '%s\n' org.cinnamon org.cinnamon.desktop.interface \\
      org.cinnamon.desktop.wm.preferences org.cinnamon.muffin \\
      org.cinnamon.desktop.keybindings org.nemo.preferences org.nemo.desktop
    if [[ \${GSETTINGS_PAD_OUTPUT:-} == 1 ]]; then
      for ((i = 0; i < 20000; i++)); do printf 'test.schema.%s\n' "\${i}"; done
    fi
    ;;
  list-keys)
    printf '%s\n' gtk-theme color-scheme font-name titlebar-font button-layout \\
      panels-enabled panels-height edge-tiling alttab-switcher-style overlay-key \\
      default-folder-viewer computer-icon-visible clock-show-date
    if [[ \${GSETTINGS_PAD_OUTPUT:-} == 1 ]]; then
      for ((i = 0; i < 20000; i++)); do printf 'test-key-%s\n' "\${i}"; done
    fi
    ;;
  get)
    key="\$2.\$3"
    if [[ -f \${DB}/\${key} ]]; then cat "\${DB}/\${key}"; else printf "'previous'\n"; fi
    ;;
  set)
    printf '%s\n' "\$4" > "\${DB}/\$2.\$3"
    ;;
  *) exit 1 ;;
esac
EOF
chmod +x "${WORK_DIR}/bin/gsettings"

export PATH="${WORK_DIR}/bin:${PATH}"
export HOME="${WORK_DIR}"

bash -n "${SCRIPT}"

# --help works and does not touch settings.
"${SCRIPT}" --help > /dev/null || fail "--help exited non-zero."

# Invalid input is rejected.
if "${SCRIPT}" --theme nosuchcolor -y --no-icons >/dev/null 2>&1; then
  fail "An invalid accent was accepted."
fi
if "${SCRIPT}" --mode sideways -y --no-icons >/dev/null 2>&1; then
  fail "An invalid mode was accepted."
fi
if "${SCRIPT}" --panel left -y --no-icons >/dev/null 2>&1; then
  fail "An invalid panel position was accepted."
fi

# Dry run changes nothing. Pad the fake backend's output to verify that early
# schema/key matches do not become false negatives under `set -o pipefail`.
GSETTINGS_PAD_OUTPUT=1 "${SCRIPT}" --dry-run --no-icons > /dev/null
if [[ -n $(ls -A "${WORK_DIR}/db") ]]; then
  fail "A dry run wrote settings."
fi
if [[ -d ${WORK_DIR}/.local/state/win11-desktop-setup ]]; then
  fail "A dry run created a restore script."
fi

# A real run applies the expected Windows 11 settings.
"${SCRIPT}" --no-icons --panel bottom --panel-height 48 -y > /dev/null

assert_value() {
  local key=$1 expected=$2 actual
  actual=$(cat "${WORK_DIR}/db/${key}" 2>/dev/null || true)
  [[ ${actual} == "${expected}" ]] || \
    fail "Expected ${key} to be '${expected}', found '${actual}'."
}

assert_value org.cinnamon.desktop.wm.preferences.button-layout "':minimize,maximize,close'"
assert_value org.cinnamon.panels-enabled "['1:0:bottom']"
assert_value org.cinnamon.panels-height "['1:48']"
assert_value org.cinnamon.muffin.edge-tiling "true"
assert_value org.cinnamon.alttab-switcher-style "'icons+thumbnails'"
assert_value org.cinnamon.desktop.keybindings.overlay-key "'Super_L'"
assert_value org.nemo.preferences.default-folder-viewer "'list-view'"
assert_value org.nemo.desktop.computer-icon-visible "true"

# The restore script records the previous values and can undo the run.
restore=$(ls -1 "${WORK_DIR}/.local/state/win11-desktop-setup"/restore-*.sh)
[[ -x ${restore} ]] || fail "No executable restore script was created."
grep -q 'button-layout' "${restore}" || fail "The restore script is missing changed keys."

"${SCRIPT}" --restore > /dev/null
assert_value org.cinnamon.desktop.wm.preferences.button-layout "'previous'"
assert_value org.cinnamon.panels-enabled "'previous'"

# A custom panel position and height are honoured.
rm -rf "${WORK_DIR}/db" "${WORK_DIR}/.local/state"
mkdir -p "${WORK_DIR}/db"
"${SCRIPT}" --no-icons --panel top --panel-height 40 -y > /dev/null
assert_value org.cinnamon.panels-enabled "['1:0:top']"
assert_value org.cinnamon.panels-height "['1:40']"

printf 'All desktop setup tests passed.\n'
