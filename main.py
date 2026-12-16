import argparse
import logging
import traceback
import os
import posixpath
import sys
from typing import Dict
from typing import List
from typing import Tuple

from gbq_connector import BigQueryClient
from gbq_connector import CloudStorageClient
from job_notifications import create_notifications
import pandas as pd
from slugify import slugify

from ftpconnection import FTPConnection

"""Configure logging level and outputs"""
logging.basicConfig(
    handlers=[
        logging.FileHandler(filename="app.log", mode="w+"),
        logging.StreamHandler(sys.stdout),
    ],
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %I:%M:%S%p %Z",
)


LOCAL_DIR = "files"

# Download mode: SEIS drops each school's files into /download/<school>/
REMOTE_DIR = "/download/"

# Upload mode: one file per school is written to /upload/<school>/demographic.txt
UPLOAD_DATASET = os.getenv("UPLOAD_DATASET")
UPLOAD_TABLE = "rpt_core__student_sped_seis_upload"
UPLOAD_SCHOOL_COLUMN = "school_name"
UPLOAD_FILE_NAME = "demographic.txt"
UPLOAD_REMOTE_DIR = "/upload"
# For testing: only upload these schools (comma-separated folder names). Blank = all schools.
UPLOAD_SCHOOLS = [s.strip() for s in (os.getenv("UPLOAD_SCHOOLS") or "").split(",") if s.strip()]
# For testing: build and check each school's file in files/, but don't upload anything.
UPLOAD_DRY_RUN = (os.getenv("UPLOAD_DRY_RUN") or "").strip().lower() in ("true", "1", "yes")

# The dbt upload model defines the SEIS column names and order; the file uses them as they come.
# The connector only checks what would make the file unusable: the SEIS Demographic File Layout
# always has 42 fields + Value1-Value15, and SEIS matches students on LocalID and Birthdate.
SEIS_COLUMN_COUNT = 57
SEIS_REQUIRED_COLUMNS = ["LocalID", "Birthdate"]
# SEIS reads the file as Windows-1252; UTF-8 accented letters (e.g. ñ) arrive garbled and fail validation.
SEIS_ENCODING = "cp1252"

notifications = create_notifications("SEIS Connector", "Mailgun", "app.log")


def remove_local_files() -> None:
    """
    Remove any leftover files from local project directory.
    """
    filelist = [f for f in os.listdir(LOCAL_DIR)]
    for filename in filelist:
        if "gitkeep" not in filename:
            os.remove(os.path.join(LOCAL_DIR, filename))


def get_files_from_ftp(ftp: FTPConnection, dir_names: List[str], file_names: List[str]) -> None:
    """
    Downloads all the files from the SFTP server and loops through the files to find all CSV files
    """
    ftp.download_all(REMOTE_DIR, LOCAL_DIR, dir_names, file_names)
    filenames = [f for f in os.listdir(LOCAL_DIR) if f.endswith(".csv")]
    logging.info(f"{len(filenames)} files downloaded. ")


def get_file_paths_and_rename(schools: list, file_kind: str) -> Dict[str, str]:
    """
    Loops through the school names from the SFTP server, and will rename each file. Returns a dictionary with a key
    pair value of file name, file path.
    """
    files = {}
    for school in schools:
        source_path = os.path.join(LOCAL_DIR, f"{school}_{file_kind}.csv")
        new_file_name = f"{slugify(school, separator='_')}_{file_kind}.csv"
        dest_path = os.path.join(LOCAL_DIR, f"{new_file_name}")
        try:
            logging.info(f"Renaming {source_path} to {dest_path}")
            os.rename(source_path, dest_path)
            files[new_file_name] = dest_path
        except FileNotFoundError:
            logging.info(f"File not found: {source_path}")
    return files


def insert_df_into_cloud(files: dict, sub_folder: str) -> None:
    """
    Converts CSV file to DataFrame and saves to Google Cloud Storage.
    """
    bucket = os.getenv("BUCKET")
    cloud_conn = CloudStorageClient()
    f_count = 0
    f_amount = len(files)
    for file, file_path in files.items():
        f_count += 1
        logging.info(f"Loading {f_count} of {f_amount}: {file}")
        df = pd.read_csv(file_path, dtype=str)
        blob = f"seis/{sub_folder}/{file}"
        cloud_conn.load_dataframe_to_cloud_as_csv(bucket, blob, df)


def run_download() -> None:
    """
    Download each school's SEIS Student and Service files from SFTP and load them into Cloud Storage.
    """
    logging.info("Fetching files from sftp server")
    file_names = ["Student.csv", "Service.csv"]
    with FTPConnection() as ftp:
        school_dir_names = ftp.get_directory_names(REMOTE_DIR)
        get_files_from_ftp(ftp, school_dir_names, file_names)

    student_files = get_file_paths_and_rename(school_dir_names, "Student")
    logging.info(f"Found {len(student_files)} student csv files.")
    service_files = get_file_paths_and_rename(school_dir_names, "Service")
    logging.info(f"Found {len(service_files)} service csv files.")

    logging.info("Connecting to cloud storage")
    if len(student_files) > 0:
        insert_df_into_cloud(student_files, "students")
    else:
        logging.info("No student csv files found")
    if len(service_files) > 0:
        insert_df_into_cloud(service_files, "services")
    else:
        logging.info("No service csv files found")


def get_upload_data() -> pd.DataFrame:
    """
    Read the SEIS upload table from BigQuery, with every value as a string and nulls as blanks.
    An empty table (e.g. in summer, with no active students) is not an error.
    """
    if not UPLOAD_DATASET:
        raise ValueError("UPLOAD_DATASET is not set.")
    logging.info(f"Reading {UPLOAD_DATASET}.{UPLOAD_TABLE} from BigQuery")
    df = BigQueryClient().get_table_as_df(UPLOAD_TABLE, UPLOAD_DATASET)
    if df is None:
        logging.info(f"{UPLOAD_DATASET}.{UPLOAD_TABLE} has no rows")
        return pd.DataFrame(columns=[UPLOAD_SCHOOL_COLUMN], dtype="string")
    df = df.astype("string").fillna("")
    # An accent stored as a letter plus a separate accent mark becomes one character, which Windows-1252 can store.
    df = df.apply(lambda col: col.str.normalize("NFC"))
    logging.info(f"Read {len(df)} rows")
    return df


def validate_upload_data(df: pd.DataFrame) -> None:
    """
    Stop the run before anything is uploaded if the data doesn't fit the SEIS file layout.
    Characters Windows-1252 can't store are handled per student, in split_unencodable_rows.
    """
    if UPLOAD_SCHOOL_COLUMN not in df.columns:
        raise ValueError(f"School column '{UPLOAD_SCHOOL_COLUMN}' is not in the upload table.")

    columns = file_columns(df)
    if len(columns) != SEIS_COLUMN_COUNT:
        raise ValueError(
            f"The SEIS layout has {SEIS_COLUMN_COUNT} columns, but the upload table has {len(columns)} "
            f"(not counting {UPLOAD_SCHOOL_COLUMN})."
        )
    missing = [c for c in SEIS_REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise ValueError(f"The upload table is missing columns SEIS needs to match students: {missing}")

    # The file is tab-delimited with no quoting, so a tab or line break inside a value would break a row.
    bad_columns = [c for c in columns if df[c].str.contains(r"[\t\r\n]", regex=True).any()]
    if bad_columns:
        raise ValueError(f"These columns have values containing a tab or line break: {bad_columns}")


def can_encode(value: str) -> bool:
    try:
        value.encode(SEIS_ENCODING)
        return True
    except UnicodeEncodeError:
        return False


def split_unencodable_rows(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    """
    Leave out students with a value Windows-1252 can't store, so everyone else still uploads.
    Returns the rows to upload and, for each student left out, "school, LocalID: columns".
    The values themselves are never logged: they're student and parent names.
    """
    columns = file_columns(df)
    bad = pd.DataFrame({c: ~df[c].map(can_encode) for c in columns}, index=df.index, dtype=bool)
    bad_rows = bad.any(axis=1)
    left_out = [
        f"{df.at[i, UPLOAD_SCHOOL_COLUMN]}, LocalID {df.at[i, 'LocalID']}: {', '.join(bad.columns[bad.loc[i]])}"
        for i in df.index[bad_rows]
    ]
    return df[~bad_rows], left_out


def file_columns(df: pd.DataFrame) -> List[str]:
    """
    The columns that go in the SEIS file: every column in the upload table's order, except the school column.
    """
    return [c for c in df.columns if c != UPLOAD_SCHOOL_COLUMN]


def write_seis_file(df: pd.DataFrame, path: str) -> None:
    """
    Write rows as a SEIS file: header row, tab-delimited, no quoting, Windows-1252.
    """
    columns = file_columns(df)
    lines = ["\t".join(columns)]
    lines += ["\t".join(row) for row in df[columns].itertuples(index=False, name=None)]
    with open(path, "w", encoding=SEIS_ENCODING, newline="") as f:
        f.write("\n".join(lines) + "\n")


def run_upload() -> None:
    """
    Upload one SEIS demographics file per school to <SFTP_UPLOAD_DIR>/<school>/<UPLOAD_FILE_NAME>.
    A school folder with no students to upload has its old file removed, so SEIS doesn't
    re-import stale data (SEIS skips a folder with no file). Folders are never created.
    Students with characters Windows-1252 can't store are left out; once everything else is
    uploaded, the run fails with a list of them so the failure email reports them.
    """
    df = get_upload_data()
    if len(df) > 0:
        validate_upload_data(df)

    no_school = df[df[UPLOAD_SCHOOL_COLUMN].str.strip() == ""]
    if len(no_school) > 0:
        logging.warning(f"Skipping {len(no_school)} rows with a blank {UPLOAD_SCHOOL_COLUMN}")
    df = df[df[UPLOAD_SCHOOL_COLUMN].str.strip() != ""]

    if UPLOAD_DRY_RUN:
        logging.info(f"UPLOAD_DRY_RUN is set: files are written to {LOCAL_DIR}/ but nothing is uploaded or removed")

    uploaded = []
    skipped = []
    removed = []
    with FTPConnection() as ftp:
        folders = sorted(ftp.get_directory_names(UPLOAD_REMOTE_DIR))
        if UPLOAD_SCHOOLS:
            unknown = [s for s in UPLOAD_SCHOOLS if s not in folders]
            if unknown:
                raise ValueError(f"UPLOAD_SCHOOLS names schools with no upload folder: {unknown}")
            logging.info(f"UPLOAD_SCHOOLS is set: only updating {', '.join(UPLOAD_SCHOOLS)}")
            folders = [f for f in folders if f in UPLOAD_SCHOOLS]
            df = df[df[UPLOAD_SCHOOL_COLUMN].isin(UPLOAD_SCHOOLS)]

        df, left_out = split_unencodable_rows(df)

        for school, school_df in df.groupby(UPLOAD_SCHOOL_COLUMN, sort=True):
            if school not in folders:
                logging.warning(f"Skipping {school}: {UPLOAD_REMOTE_DIR}/{school} does not exist on the SFTP server")
                skipped.append(school)
                continue
            remote_path = posixpath.join(UPLOAD_REMOTE_DIR, school, UPLOAD_FILE_NAME)
            local_path = os.path.join(LOCAL_DIR, f"{slugify(school, separator='_')}_{UPLOAD_FILE_NAME}")
            write_seis_file(school_df, local_path)
            logging.info(f"{school}: {len(school_df)} students")
            if UPLOAD_DRY_RUN:
                logging.info(f"Dry run: would upload {local_path} -> {remote_path}")
            else:
                ftp.upload_file(local_path, remote_path)
            uploaded.append(school)

        for school in folders:
            if school in uploaded:
                continue
            remote_path = posixpath.join(UPLOAD_REMOTE_DIR, school, UPLOAD_FILE_NAME)
            if UPLOAD_DRY_RUN:
                logging.info(f"Dry run: would remove {remote_path} if present ({school} has no students to upload)")
            elif ftp.remove_file(remote_path):
                removed.append(school)

    verb = "Dry run: built (not uploaded) files" if UPLOAD_DRY_RUN else "Uploaded files"
    logging.info(f"{verb} for {len(uploaded)} schools: {', '.join(uploaded) or 'none'}")
    if removed:
        logging.warning(f"Removed the old file for {len(removed)} schools with no students to upload: {', '.join(removed)}")
    if skipped:
        logging.warning(f"Skipped {len(skipped)} schools with no upload folder: {', '.join(skipped)}")
    if left_out:
        others = "was built normally (dry run: nothing uploaded)" if UPLOAD_DRY_RUN else "was uploaded normally"
        raise ValueError(
            f"{len(left_out)} students were left out because they have characters that can't be written in "
            f"Windows-1252. Every other student {others}. Fix these in the source data:\n" + "\n".join(left_out)
        )


def main(mode: str) -> None:
    logging.info("Removing old local files")
    remove_local_files()
    if mode == "upload":
        run_upload()
    else:
        run_download()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SEIS Connector")
    parser.add_argument(
        "mode",
        nargs="?",
        default="download",
        choices=["download", "upload"],
        help="download: SEIS files from SFTP to Cloud Storage (default). "
             "upload: the SEIS demographics file from BigQuery to SFTP.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        main(args.mode)
        notifications.notify()
    except Exception as e:
        logging.exception(e)
        error_message = traceback.format_exc()
        notifications.notify(error_message=error_message)
