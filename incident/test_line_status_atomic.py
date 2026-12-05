"""A line status report whose stations cannot be attached must leave nothing behind.

The report row and its stations are two writes. Without one transaction around
both, a failure on the second left the report stored without its stations.
"""

from unittest import mock

from asgiref.sync import async_to_sync
from django.db import IntegrityError
from django.test import TestCase

from common.models import User
from incident import services
from incident.enums import PassengerStatus
from incident.models import LineStatusReport
from operation.models import Line


class LineStatusReportAtomicTests(TestCase):
    def test_failed_station_attach_leaves_no_report(self):
        user = User.objects.create(firebase_id="line-status-atomic")
        line = Line.objects.create(
            code="ATM", display_name="Atomic Line", display_color="#000000"
        )

        # Forced, not a real unknown ID: Postgres checks that foreign key only at
        # COMMIT, which a ``TestCase`` never reaches.
        with (
            mock.patch.object(
                LineStatusReport.stations.related_manager_cls,
                "set",
                side_effect=IntegrityError("unknown station"),
            ),
            self.assertRaises(IntegrityError),
        ):
            async_to_sync(services.submit_line_status_report)(
                user,
                line_id=line.id,
                status=PassengerStatus.BUSY,
                station_ids=[999_999],
                delay_minutes=None,
                notes="",
            )

        self.assertEqual(LineStatusReport.objects.count(), 0)
