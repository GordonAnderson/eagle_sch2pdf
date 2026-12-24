#!/bin/bash
# Double-click this file in Finder to run eagle_sch2pdf.py with a file-picker
# dialog. Keep this file in the same folder as eagle_sch2pdf.py.

cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 was not found on this Mac. Install Python 3 first"
    echo "(e.g. from python.org, or 'brew install python'), then try again."
    read -p "Press Enter to close this window..."
    exit 1
fi

python3 eagle_sch2pdf.py
status=$?

if [ $status -ne 0 ]; then
    echo
    echo "eagle_sch2pdf.py exited with an error (see above)."
    read -p "Press Enter to close this window..."
fi
