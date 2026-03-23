# Copyright (C) 2026 Red Hat, Inc.
#
# This work is licensed under the GNU GPLv2 or later.
# See the COPYING file in the top-level directory.

import uuid


class vmmFolder:
    """
    Lightweight data object representing a user-created folder
    in the VM list tree hierarchy.
    """
    def __init__(self, folder_id, name, conn_uri, parent_folder_id=None):
        self.folder_id = folder_id or str(uuid.uuid4())
        self.name = name
        self.conn_uri = conn_uri
        self.parent_folder_id = parent_folder_id
