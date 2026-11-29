REMOTE_PI_HOST=100.73.91.18
REMOTE_PI_USER=dennis
REMOTE_FOLDER=/home/dennis/Music/
LOCAL_FOLDER=/home/nkrueger/Music/

# Bail if the folder is missing: with a plain `cd ...;` a failed cd left rsync
# running from the current directory (the dashboard's repo) instead.
cd "$LOCAL_FOLDER" || { echo "Error: $LOCAL_FOLDER not found"; exit 1; }
rsync -rRPv . "$REMOTE_PI_USER@$REMOTE_PI_HOST:$REMOTE_FOLDER"
