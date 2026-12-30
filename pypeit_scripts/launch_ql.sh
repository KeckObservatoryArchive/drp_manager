#!/usr/bin/bash

# Run everything on UTC: this script's log filename, ginga's log timestamps,
# and everything the quicklook viewer creates.  The viewer expands strftime
# codes in ~/.pypeit/quicklook.cfg path templates (e.g. reduced_path_template)
# and names its per-reduction run folders using the process's local time,
# while pypeit_ql_cals.py names its output folders by UT date.
export TZ=UTC

logfile=$(date +%Y%m%d)
logfile="/drp/logs/quicklook/$logfile.log"
echo $logfile

/usr/local/anaconda3/bin/conda run -n pypeit_ql --live-stream ginga --loglevel=20 --stderr --log "$logfile"
