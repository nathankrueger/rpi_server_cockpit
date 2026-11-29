#!/bin/bash

set -e

### NOTE: To use this, a sudoers entry is required: /etc/sudoers.d/pi-dashboard-media-library
#
#   # Command alias for minidlna configuration management
#   Cmnd_Alias MINIDLNA_CMDS = /usr/bin/sed -i * /etc/minidlna.conf, \
#                               /usr/bin/grep * /etc/minidlna.conf, \
#                               /usr/bin/tee -a /etc/minidlna.conf, \
#                               /usr/bin/systemctl restart minidlna, \
#                               /usr/bin/systemctl is-active minidlna, \
#                               /usr/sbin/service minidlna force-reload
#
#   # Allow nkrueger to manage minidlna without password
#   nkrueger ALL=(root) NOPASSWD: MINIDLNA_CMDS


# Default media folder line to add/remove from minidlna.conf
DEFAULT_MEDIA_FOLDER="media_dir=V,/media/nkrueger/Elements6TB/"

# MiniDLNA configuration file (overridable for tests; the sudoers entry above
# only covers /etc/minidlna.conf, so pointing it elsewhere gains no privilege)
MINIDLNA_CONF="${MINIDLNA_CONF:-/etc/minidlna.conf}"

# Function to display help message
show_help() {
    cat << EOF
Usage: $0 [OPTION]

Manage MiniDLNA media directory configuration.

Options:
  -h, --help                Show this help message and exit
  -q, --query               List all media_dir lines currently in minidlna.conf
  -e, --enable[=MEDIA_LINE] Add media directory line to minidlna.conf
                            If MEDIA_LINE is not provided, uses default:
                            $DEFAULT_MEDIA_FOLDER
  -d, --disable[=MEDIA_LINE] Remove media directory line from minidlna.conf
                            If MEDIA_LINE is not provided, uses default:
                            $DEFAULT_MEDIA_FOLDER
  -r, --rescan              Trigger media library rescan by reloading minidlna

Examples:
  Query current media directories:
    $0 -q

  Enable default media folder:
    $0 -e

  Enable custom media folder (note: short options use space, not =):
    $0 -e 'media_dir=V,/media/other/path/'
    $0 --enable='media_dir=V,/media/other/path/'

  Disable default media folder:
    $0 -d

  Disable specific media folder:
    $0 -d 'media_dir=V,/media/other/path/'
    $0 --disable='media_dir=V,/media/other/path/'

  Rescan media library:
    $0 -r

Notes:
  - The script automatically restarts the minidlna service after changes
  - Requires sudo permissions (see sudoers configuration in script header)

EOF
    exit 0
}

# Custom argument parsing (getopt doesn't handle optional args well with short options)
ACTION=""
MEDIA_LINE=""

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            show_help
            ;;
        -q|--query)
            ACTION="query"
            shift
            ;;
        -r|--rescan)
            ACTION="rescan"
            shift
            ;;
        -e|--enable)
            ACTION="enable"
            shift
            # Check if next arg exists and doesn't start with -
            if [ $# -gt 0 ] && [[ ! "$1" =~ ^- ]]; then
                MEDIA_LINE="$1"
                shift
            else
                MEDIA_LINE="$DEFAULT_MEDIA_FOLDER"
            fi
            ;;
        --enable=*)
            ACTION="enable"
            MEDIA_LINE="${1#*=}"
            shift
            ;;
        -d|--disable)
            ACTION="disable"
            shift
            # Check if next arg exists and doesn't start with -
            if [ $# -gt 0 ] && [[ ! "$1" =~ ^- ]]; then
                MEDIA_LINE="$1"
                shift
            else
                MEDIA_LINE="$DEFAULT_MEDIA_FOLDER"
            fi
            ;;
        --disable=*)
            ACTION="disable"
            MEDIA_LINE="${1#*=}"
            shift
            ;;
        *)
            echo "Unknown option: $1"
            show_help
            ;;
    esac
done

# Validate that an action was specified
if [ -z "$ACTION" ]; then
    echo "Error: Must specify either --query, --enable, --disable, or --rescan"
    exit 1
fi

# Check if minidlna.conf exists
if [ ! -f "$MINIDLNA_CONF" ]; then
    echo "Error: $MINIDLNA_CONF not found"
    exit 1
fi

# Handle query action
if [ "$ACTION" = "query" ]; then
    echo "Media directories configured in $MINIDLNA_CONF:"
    echo ""
    MEDIA_DIRS=$(sudo grep "^media_dir=" "$MINIDLNA_CONF")
    if [ -z "$MEDIA_DIRS" ]; then
        echo "  (none found)"
    else
        echo "$MEDIA_DIRS" | while IFS= read -r line; do
            echo "  $line"
        done
    fi
    exit 0
fi

# Handle rescan action
if [ "$ACTION" = "rescan" ]; then
    # Check if minidlna service is running
    if ! systemctl is-active --quiet minidlna; then
        echo "Error: minidlna service is not running"
        exit 1
    fi

    echo "Triggering media library rescan..."
    sudo service minidlna force-reload
    echo "Library rescan initiated successfully"
    exit 0
fi

# MEDIA_LINE arrives from the dashboard's free-form Arguments box and is
# written into a root-owned config file, so only accept a single media_dir
# line: anything else (another directive, or an embedded newline adding one)
# is refused rather than appended to /etc/minidlna.conf.
if [[ ! "$MEDIA_LINE" =~ ^media_dir=[^[:cntrl:]]+$ ]]; then
    echo "Error: MEDIA_LINE must be a single 'media_dir=...' line (got: '$MEDIA_LINE')"
    exit 1
fi

# Escape a literal string for use inside a sed /regex/ (BRE metacharacters and
# the / delimiter), so a line is matched exactly rather than as a pattern - an
# unescaped '.' or '*' used to let `-d` delete unrelated lines.
sed_escape() {
    printf '%s' "$1" | sed 's/[][\/.^$*]/\\&/g'
}

if [ "$ACTION" = "enable" ]; then
    # Check if the exact line already exists (-x: whole line, not a substring,
    # so /media/a/ isn't "already present" just because /media/a/b/ is)
    if sudo grep -qxF "$MEDIA_LINE" "$MINIDLNA_CONF"; then
        echo "Media line already exists in $MINIDLNA_CONF"
        echo "Line: $MEDIA_LINE"
    else
        # Check if we need to remove the default line first (replace behavior)
        if [ "$MEDIA_LINE" != "$DEFAULT_MEDIA_FOLDER" ]; then
            # Remove default line if it exists
            sudo sed -i "/^$(sed_escape "$DEFAULT_MEDIA_FOLDER")\$/d" "$MINIDLNA_CONF"
        fi

        # Add the new line
        echo "$MEDIA_LINE" | sudo tee -a "$MINIDLNA_CONF" > /dev/null
        echo "Added media line to $MINIDLNA_CONF"
        echo "Line: $MEDIA_LINE"

        # Restart minidlna service if it's running
        if systemctl is-active --quiet minidlna; then
            echo "Restarting minidlna service..."
            sudo systemctl restart minidlna
        fi
    fi
elif [ "$ACTION" = "disable" ]; then
    # Check if the line exists
    if sudo grep -qxF "$MEDIA_LINE" "$MINIDLNA_CONF"; then
        # Remove exactly that line
        sudo sed -i "/^$(sed_escape "$MEDIA_LINE")\$/d" "$MINIDLNA_CONF"
        echo "Removed media line from $MINIDLNA_CONF"
        echo "Line: $MEDIA_LINE"

        # Restart minidlna service if it's running
        if systemctl is-active --quiet minidlna; then
            echo "Restarting minidlna service..."
            sudo systemctl restart minidlna
        fi
    else
        echo "Media line not found in $MINIDLNA_CONF"
        echo "Line: $MEDIA_LINE"
    fi
fi

exit 0
