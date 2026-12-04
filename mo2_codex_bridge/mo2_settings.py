"""Read the native setting for the active MO2 instance on its GUI thread."""
from pathlib import Path
import stat

from .common import contained_path


def instance_directory():
    from PyQt6.QtCore import QCoreApplication

    application = QCoreApplication.instance()
    return application.property('dataPath') if application is not None else None


def core_prefix_required():
    """Use MO2's QSettings location and default to protecting the prefix."""
    try:
        from PyQt6.QtCore import QSettings

        directory = instance_directory()
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            return True
        root = Path(directory)
        if any(path.is_symlink() or path.is_junction() for path in (root, *root.parents)):
            return True
        path = contained_path(root, 'ModOrganizer.ini')
        identity = path.lstat()
        if (not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1
                or getattr(identity, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return True
        # Same-file QSettings objects share this process's pending settings.
        # Read only our key and leave native settings synchronization alone.
        settings = QSettings(path.as_posix(), QSettings.Format.IniFormat)
        value = settings.value('Settings/force_enable_core_files', True)
        if settings.status() == QSettings.Status.NoError:
            return not (value is False or isinstance(value, str) and value.lower() == 'false')
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass
    return True
