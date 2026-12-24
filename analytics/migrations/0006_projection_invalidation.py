"""Include bulk imports, SQL corrections and soft removals in refresh scheduling."""
from django.db import migrations

# Small, fixed set of workspace projections. Statement triggers coalesce writes
# and roll back with the evidence. Authorization changes fail closed until rebuilt.
TABLES = {
    "analytics_metricobservation": "UPDATE DELETE",
    "analytics_metricdefinition": "UPDATE DELETE",
    "analytics_metricseries": "UPDATE DELETE",
    "provenance_sourcerecord": "UPDATE DELETE",
    "provenance_syncrun": "DELETE",
    "provenance_connection": "UPDATE DELETE",
    "artists_artist": "UPDATE DELETE",
    "artists_organization": "UPDATE DELETE",
    "artists_service": "UPDATE DELETE",
    "artists_artistprofilelink": "UPDATE DELETE",
    "artists_artistresourcegrant": "UPDATE DELETE",
    "catalog_recording": "UPDATE DELETE",
    "catalog_recordingartist": "UPDATE DELETE",
    "catalog_recordingplatformmatch": "UPDATE DELETE",

    "portal_operationremoval": "INSERT UPDATE DELETE",
    "portal_editorialchange": "INSERT UPDATE DELETE",
}

CREATE = """
CREATE FUNCTION analytics_request_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE restricted boolean := position(TG_OP in TG_ARGV[0]) > 0;
BEGIN
  UPDATE analytics_dashboardsnapshot SET dirty=true, build_token=NULL,
    revoked=(revoked OR restricted)
    WHERE NOT dirty OR build_token IS NOT NULL OR (restricted AND NOT revoked);
  RETURN NULL;
END;
$$;
"""
DROP = ""
for table, events in TABLES.items():
    CREATE += f"""CREATE TRIGGER dashboard_change AFTER INSERT OR UPDATE OR DELETE ON {table}
        FOR EACH STATEMENT EXECUTE FUNCTION analytics_request_refresh('{events}');"""
    DROP += f"DROP TRIGGER dashboard_change ON {table};"
CREATE += """CREATE TRIGGER dashboard_change AFTER UPDATE OF service_id, object_type, external_id OR DELETE
    ON catalog_platformobject FOR EACH STATEMENT EXECUTE FUNCTION analytics_request_refresh('UPDATE DELETE');
CREATE TRIGGER dashboard_change AFTER UPDATE OF connection_id, job_type OR DELETE
    ON provenance_syncjob FOR EACH STATEMENT EXECUTE FUNCTION analytics_request_refresh('UPDATE DELETE');"""
DROP += "DROP TRIGGER dashboard_change ON catalog_platformobject; DROP TRIGGER dashboard_change ON provenance_syncjob; DROP FUNCTION analytics_request_refresh();"


class Migration(migrations.Migration):
    dependencies = [
        ("analytics", "0005_dashboard_snapshot"),
        ("catalog", "0010_releasetrack_editorial_archive"),
        ("portal", "0004_operationremoval"),
        ("provenance", "0004_alter_connection_auth_type_alter_connection_status_and_more"),
    ]
    operations = [migrations.RunSQL(CREATE, DROP)]
