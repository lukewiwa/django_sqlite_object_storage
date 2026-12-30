from django.db.backends.sqlite3 import creation


class DatabaseCreation(creation.DatabaseCreation):
    def create_test_db(self, *args, **kwargs):
        # Never let a test run near the real object. This dict is shared by
        # every connection to this alias, including ones in other threads.
        self.connection.settings_dict["OBJECT_STORAGE"] = None
        return super().create_test_db(*args, **kwargs)
