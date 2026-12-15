import logging
import os
from typing import List

import paramiko


FTP_HOST = os.getenv("FTP_HOST")
FTP_PORT = int(os.getenv("FTP_PORT", 22))
FTP_USER = os.getenv("FTP_USER")
FTP_PWD = os.getenv("FTP_PWD")
HOST_KEYS_PATH = "/root/.ssh/known_hosts"
CONNECTION_TIMEOUT = 30


class FTPConnection:
    """
    An FTP server connection object for downloading and managing files on an FTP server.
    """

    def __init__(self):
        """
        Initialize SFTP connection using paramiko. The server's host key must be present in the
        known hosts file at HOST_KEYS_PATH, otherwise the connection is rejected.
        """
        key = paramiko.RSAKey.from_private_key_file("/root/.ssh/seis_pipeline")

        self.client = paramiko.SSHClient()
        self.client.load_host_keys(HOST_KEYS_PATH)
        self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        self.client.connect(
            hostname=FTP_HOST,
            username=FTP_USER,
            pkey=key,
            look_for_keys=False,
            allow_agent=False,
        )
        self.ftpsrv = self.client.open_sftp()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.close()

    def close(self) -> None:
        """
        Close the SFTP session and the underlying SSH connection.
        """
        self.ftpsrv.close()
        self.client.close()

    def get_directory_names(self, remote_dir_path: str) -> List[str]:
        """
        Return a list of all the directory names. For SEIS, the directory names are the school names.

        Params:
            remotedir (str): path of the remote directory.

        Return:
            list: string names of the directories.
        """
        return self.ftpsrv.listdir(remote_dir_path)

    def download_all(
            self,
            remote_dir_path: str,
            local_dir_path: str,
            sub_dir_names: List[str],
            file_names: List[str]
    ) -> None:
        """
        Loop through all sub-directories and download the files defined in init.
        """
        for school in sub_dir_names:
            for file_name in file_names:
                if remote_dir_path == "/":
                    source = f"/{school}/{file_name}"
                else:
                    source = f"{remote_dir_path}/{school}/{file_name}"
                destination = f"{local_dir_path}/{school}_{file_name}"
                logging.info(f"Downloading {source} -> {destination}")
                try:
                    self.ftpsrv.get(
                        source,
                        destination,
                    )
                except FileNotFoundError as e:
                    logging.info(f"File not found: {source}")

    def exists(self, remote_path: str) -> bool:
        """
        Return True if the remote file or directory exists.
        """
        try:
            self.ftpsrv.stat(remote_path)
            return True
        except FileNotFoundError:
            return False

    def remove_file(self, remote_path: str) -> None:
        """
        Delete a remote file.
        """
        logging.info(f"Removing {remote_path}")
        self.ftpsrv.remove(remote_path)

    def upload_file(self, local_path: str, remote_path: str) -> None:
        """
        Upload a local file to remote_path, replacing any file already there.

        The file is written to a temporary name first and then renamed, so a reader
        never sees a half-written file at remote_path.
        """
        temp_path = f"{remote_path}.tmp"
        logging.info(f"Uploading {local_path} -> {remote_path}")
        self.ftpsrv.put(local_path, temp_path)
        self.ftpsrv.posix_rename(temp_path, remote_path)
