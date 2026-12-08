"""Explicit private-directory composition; never creates APPDATA/user DB by import."""

from ..security.private_directory import PrivateDirectory
from .session_archive import SessionArchive


class PrivateArchiveWorkspace:
    def __init__(self,directory,archive):
        self.directory=directory;self.archive=archive

    @classmethod
    def create(cls,session,parent,name,*,user_confirmed=False,generation_validator=None):
        directory=PrivateDirectory.create(parent,name,user_confirmed=user_confirmed)
        try:
            archive=SessionArchive(session,directory.file_path('sessions.db'),generation_validator=generation_validator,
                                   path_guard=lambda:directory.file_path('sessions.db'))
            return cls(directory,archive)
        except Exception:
            directory.close();raise

    def close(self):
        try:self.archive.close()
        finally:self.directory.close()
