# seis_connector
ETL pipeline that moves files between Google Cloud and an SFTP server connected to SEIS ([Special Education Information System](https://www.sjcoe.org/CodeStack/SEIS.aspx)). It has two modes:

- **download** (default): downloads each school's student and services files that SEIS drops on the SFTP server, and loads them into Google Cloud Storage.
- **upload**: reads the SEIS demographics table from BigQuery and uploads one `demographic.txt` file per school for SEIS to import.

## Pre-requisites:
This connector iteratively pulls files from an SFTP server. In order to use this code, you will need to have an SFTP server that is already set up and contains the SEIS files.

The SFTP server has two folders, each with one sub-folder per school (the same short school names in both):

```
/download/<school>/   SEIS drops Student and Service files here nightly (.csv, .txt, .xml)
/upload/<school>/     the connector writes demographic.txt here for SEIS to pick up
```

Files are exchanged nightly. This automated data file export is set up in partnership with the [San Joaquin County Office of Education (SJCOE) SEIS team](https://www.sjcoe.org/CodeStack/SEIS.aspx).

Note: SEIS drops three different file formats with the same data (.csv, .txt, .xml), and download mode only processes the .csv files.

### Upload file format
Upload mode writes one file per school, following the SEIS Demographic File Layout:

- Named `demographic.txt` (lowercase, case-sensitive), tab-delimited, no quoting, Windows-1252, with a header row. SEIS reads files as Windows-1252, so UTF-8 accented letters (é, ñ) arrive garbled and fail validation. Values are first converted to Unicode NFC form, so an accent stored as a letter plus a separate accent mark becomes a single character that Windows-1252 can store.
- The columns and their order come from the BigQuery table (the dbt model is the source of truth for the SEIS layout). The table's school column is used only to choose the folder and is not written to the file.
- Blank values don't overwrite data in SEIS.
- Special characters tested in SEIS dev (December 2026):
  - Accepted: hyphens, straight and curly apostrophes (' ’), commas, digits, accented letters (é, ñ, ú), and `#` and `@` in address and email fields.
  - Rejected: parentheses, with "Contains invalid special character(s)". The dbt model removes parenthetical text from the name columns.
  - Anything not listed here hasn't been tested. Check the SEIS validation log after a data change that brings in new characters.
- The run stops before uploading anything if the table doesn't have 57 columns besides the school column (the SEIS layout's 42 fields + Value1–Value15), is missing `LocalID` or `Birthdate`, or has a value containing a tab or a line break.
- A student with a value that can't be written in Windows-1252 is left out of their school's file, and everyone else still uploads. After all uploads and removals finish, the run fails and the failure email lists each student left out by school, `LocalID` and column names (never the values, which are student and parent names). A dry run reports the same list. If every student at a school is left out, the school is treated as having no students.
- A school with no `/upload/<school>/` folder is skipped and logged. Folders are never created.
- A school folder with no students to upload has its old `demographic.txt` removed. SEIS re-imports whatever file is in the folder every night, and skips a folder with no file, so this stops SEIS from re-importing stale data. In summer, when the table is empty, every school's file is removed and the upload is paused until students return. An empty table is a normal run, not an error.
- Each file is uploaded as `demographic.txt.tmp` and then renamed, so SEIS never reads a half-written file.

## Dependencies:

- Python3
- [Pipenv](https://pipenv.readthedocs.io/en/latest/)
- [Docker](https://www.docker.com/)

## Getting Started

### Setup Environment

1. Clone this repo

```
git clone https://github.com/kippnorcal/seis_connector.git
```

2. Create .env file with project secrets

The environment file should fit the following template:

```
# Google Cloud Credentials
GOOGLE_APPLICATION_CREDENTIALS=
GBQ_PROJECT=
BUCKET=

# FTP variables
FTP_HOST=
FTP_PORT=  # optional, defaults to 22
FTP_USER=
FTP_PWD=

# Upload mode
UPLOAD_DATASET=  # BigQuery dataset holding rpt_core__student_sped_seis_upload (project comes from GBQ_PROJECT)
UPLOAD_SCHOOLS=  # optional, for testing: comma-separated school folder names to update; blank = all schools
UPLOAD_DRY_RUN=  # optional, for testing: true = build and check the files in files/ but don't upload or remove anything

# Email Credentials
FROM_ADDRESS=
TO_ADDRESS=
MG_API_KEY=
MG_API_URL=
MG_DOMAIN=
```

3. Mount the SFTP server's host keys

The connection verifies the SFTP server's identity against a known_hosts file and rejects any server whose key is not listed. Mount that file into the container and set `HOST_KEYS_PATH` in `ftpconnection.py` to its path inside the container.

## Build the Docker image

```
$ docker build -t seis .
```

## Run the job
```
$ docker run --rm -it seis            # download (default)
$ docker run --rm -it seis download
$ docker run --rm -it seis upload
```

On the server, cron runs `run_seis.sh`, which takes the same optional mode argument (`run_seis.sh upload`) and keeps a separate lock per mode.

## Run the job with volume mapping
```
$ docker run --rm -it -v ${PWD}:/code/ seis
```
