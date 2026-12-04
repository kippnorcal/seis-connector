import argparse
import logging
import traceback
import os
import posixpath
import sys
from typing import Dict
from typing import List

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

# Download mode: SEIS drops each school's files into <SFTP_DOWNLOAD_DIR>/<school>/
REMOTE_DIR = os.getenv("SFTP_DOWNLOAD_DIR") or "/download/"

# Upload mode: one file per school is written to <SFTP_UPLOAD_DIR>/<school>/<UPLOAD_FILE_NAME>
UPLOAD_DATASET = os.getenv("UPLOAD_DATASET")
UPLOAD_TABLE = os.getenv("UPLOAD_TABLE") or "rpt_core__student_sped_seis_upload"
UPLOAD_SCHOOL_COLUMN = os.getenv("UPLOAD_SCHOOL_COLUMN") or "school_name"
UPLOAD_FILE_NAME = os.getenv("UPLOAD_FILE_NAME") or "demographic.txt"
UPLOAD_REMOTE_DIR = os.getenv("SFTP_UPLOAD_DIR") or "/upload"
# For testing: only upload these schools (comma-separated folder names). Blank = all schools.
UPLOAD_SCHOOLS = [s.strip() for s in (os.getenv("UPLOAD_SCHOOLS") or "").split(",") if s.strip()]
# For testing: build and check each school's file in files/, but don't upload anything.
UPLOAD_DRY_RUN = (os.getenv("UPLOAD_DRY_RUN") or "").strip().lower() in ("true", "1", "yes")

# The SEIS Demographic File Layout: 42 fields + Value1-Value15, in this exact order.
# The upload table must have exactly these columns (plus the school routing column).
SEIS_COLUMNS = [
    "LocalID", "SSID", "SSN", "LastName", "FirstName", "MiddleName", "Ethnicity",
    "Race1", "Race2", "Race3", "Gender", "Birthdate", "Migrant", "ELL", "GradeLevelCode",
    "ParentGuardian1LastName", "ParentGuardian1FirstName", "ParentGuardian1Line1",
    "ParentGuardian1City", "ParentGuardian1StateProvince", "ParentGuardian1PostalCode",
    "ParentGuardian1MailingAddress", "ParentGuardian1MailingCity",
    "ParentGuardian1MailingStateProvince", "ParentGuardian1MailingPostalCode",
    "ParentGuardian2LastName", "ParentGuardian2FirstName", "ParentGuardian2Line1",
    "ParentGuardian2City", "ParentGuardian2StateProvince", "ParentGuardian2PostalCode",
    "ParentGuardian1HomePhone", "ParentGuardian1CellPhone", "ParentGuardian1OtherPhone",
    "ParentGuardian1EmailAddress", "ParentGuardian1FatherWorkPhone",
    "ParentGuardian1MotherWorkPhone", "ParentGuardian2HomePhone", "ParentGuardian2CellPhone",
    "ParentGuardian2OtherPhone", "ParentGuardian2EmailAddress", "ParentGuardian2WorkPhone",
] + [f"Value{i}" for i in range(1, 16)]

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
    """
    if not UPLOAD_DATASET:
        raise ValueError("UPLOAD_DATASET is not set.")
    logging.info(f"Reading {UPLOAD_DATASET}.{UPLOAD_TABLE} from BigQuery")
    df = BigQueryClient().get_table_as_df(UPLOAD_TABLE, UPLOAD_DATASET)
    if df is None:
        raise ValueError(f"{UPLOAD_DATASET}.{UPLOAD_TABLE} returned no rows; nothing was uploaded.")
    df = df.astype("string").fillna("")
    logging.info(f"Read {len(df)} rows")
    return df


def validate_upload_data(df: pd.DataFrame) -> None:
    """
    Stop the run before anything is uploaded if the data doesn't fit the SEIS file layout.
    """
    if UPLOAD_SCHOOL_COLUMN not in df.columns:
        raise ValueError(f"School column '{UPLOAD_SCHOOL_COLUMN}' is not in the upload table.")

    file_columns = [c for c in df.columns if c != UPLOAD_SCHOOL_COLUMN]
    if file_columns != SEIS_COLUMNS:
        missing = [c for c in SEIS_COLUMNS if c not in file_columns]
        extra = [c for c in file_columns if c not in SEIS_COLUMNS]
        raise ValueError(
            "Upload table columns don't match the SEIS layout "
            f"(expected {len(SEIS_COLUMNS)}, found {len(file_columns)}). "
            f"Missing: {missing or 'none'}. Extra: {extra or 'none'}. "
            "If none are missing or extra, the column order is wrong."
        )

    # The file is tab-delimited with no quoting, so a tab or line break inside a value would break a row.
    bad_columns = [c for c in SEIS_COLUMNS if df[c].str.contains(r"[\t\r\n]", regex=True).any()]
    if bad_columns:
        raise ValueError(f"These columns have values containing a tab or line break: {bad_columns}")


def write_seis_file(df: pd.DataFrame, path: str) -> None:
    """
    Write rows as a SEIS file: header row, tab-delimited, no quoting, UTF-8.
    """
    lines = ["\t".join(SEIS_COLUMNS)]
    lines += ["\t".join(row) for row in df[SEIS_COLUMNS].itertuples(index=False, name=None)]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(lines) + "\n")


def run_upload() -> None:
    """
    Upload one SEIS demographics file per school to <SFTP_UPLOAD_DIR>/<school>/<UPLOAD_FILE_NAME>.
    Schools without an upload folder are skipped and logged; folders are never created.
    """
    df = get_upload_data()
    validate_upload_data(df)

    no_school = df[df[UPLOAD_SCHOOL_COLUMN].str.strip() == ""]
    if len(no_school) > 0:
        logging.warning(f"Skipping {len(no_school)} rows with a blank {UPLOAD_SCHOOL_COLUMN}")
    df = df[df[UPLOAD_SCHOOL_COLUMN].str.strip() != ""]

    if UPLOAD_SCHOOLS:
        unknown = [s for s in UPLOAD_SCHOOLS if s not in set(df[UPLOAD_SCHOOL_COLUMN])]
        if unknown:
            raise ValueError(f"UPLOAD_SCHOOLS names schools not in the upload table: {unknown}")
        logging.info(f"UPLOAD_SCHOOLS is set: only uploading {', '.join(UPLOAD_SCHOOLS)}")
        df = df[df[UPLOAD_SCHOOL_COLUMN].isin(UPLOAD_SCHOOLS)]
    if UPLOAD_DRY_RUN:
        logging.info(f"UPLOAD_DRY_RUN is set: files are written to {LOCAL_DIR}/ but not uploaded")

    uploaded = []
    skipped = []
    with FTPConnection() as ftp:
        for school, school_df in df.groupby(UPLOAD_SCHOOL_COLUMN, sort=True):
            remote_dir = posixpath.join(UPLOAD_REMOTE_DIR, school)
            if not ftp.dir_exists(remote_dir):
                logging.warning(f"Skipping {school}: {remote_dir} does not exist on the SFTP server")
                skipped.append(school)
                continue
            local_path = os.path.join(LOCAL_DIR, f"{slugify(school, separator='_')}_{UPLOAD_FILE_NAME}")
            write_seis_file(school_df, local_path)
            logging.info(f"{school}: {len(school_df)} students")
            if UPLOAD_DRY_RUN:
                logging.info(f"Dry run: would upload {local_path} -> {posixpath.join(remote_dir, UPLOAD_FILE_NAME)}")
            else:
                ftp.upload_file(local_path, posixpath.join(remote_dir, UPLOAD_FILE_NAME))
            uploaded.append(school)

    verb = "Dry run: built (not uploaded) files" if UPLOAD_DRY_RUN else "Uploaded files"
    logging.info(f"{verb} for {len(uploaded)} schools: {', '.join(uploaded) or 'none'}")
    if skipped:
        logging.warning(f"Skipped {len(skipped)} schools with no upload folder: {', '.join(skipped)}")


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
