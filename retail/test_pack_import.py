import csv
import io
import os
import tempfile
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.core.management import call_command, CommandError
from django.test import TestCase

from accounts.models import User
from businesses.models import Business
from expenses.models import ExpenseCategory
from products.models import Category, Product
from sales.models import Payment, Sale, SaleItem

from .management.commands.import_shop_records import CSV_HEADERS
from .models import DemoRecord


class ImportShopRecordsCommandTests(TestCase):
    def setUp(self):
        self.business = Business.objects.create(
            name="Shop Pack Import",
            email="pack-import@example.com",
            phone_number="0712345678",
        )
        self.user = User.objects.create_user(
            email="pack-owner@example.com",
            password="test",
            role="OWNER",
            business=self.business,
        )
        Category.objects.create(
            business=self.business,
            name="Food & Staples",
            display_order=9,
        )
        ExpenseCategory.objects.create(
            business=self.business,
            name="Utilities",
        )

    def create_archive(self):
        records = {name: [] for name in CSV_HEADERS}
        records["categories"] = [{"name": "Food & Staples", "sort_order": "0"}]
        records["customers"] = [{
            "name": "Njeri Mwangi",
            "phone": "0711222333",
            "credit_limit": "1000",
            "communication_consent": "no",
            "notes": "",
        }]
        records["products"] = [{
            "sku": "FS-001",
            "name": "Chocolate Bar",
            "category": "Food & Staples",
            "unit": "pcs",
            "barcode": "1234567890128",
            "buying_price": "80",
            "selling_price": "100",
            "reorder_level": "2",
            "reorder_quantity": "10",
            "min_stock": "1",
            "max_stock": "20",
            "supplier": "",
            "expected_final_stock": "3",
        }]
        records["sales"] = [{
            "sale_ref": "S-00001",
            "scenario_ref": "",
            "days_ago": "1",
            "time": "10:30",
            "customer": "Njeri Mwangi",
            "recorded_by_role": "owner",
            "payment_method": "cash",
            "mpesa_reference": "",
            "status": "completed",
            "discount": "0",
            "subtotal": "100",
            "total": "100",
            "credit_due_days_ago": "",
            "note": "",
        }]
        records["sale_lines"] = [{
            "sale_ref": "S-00001",
            "sku": "FS-001",
            "quantity": "1",
            "unit_price": "100",
            "unit_cost": "80",
        }]
        handle, path = tempfile.mkstemp(suffix=".zip")
        os.close(handle)
        with zipfile.ZipFile(path, "w") as archive:
            for name, fields in CSV_HEADERS.items():
                output = io.StringIO(newline="")
                writer = csv.DictWriter(output, fieldnames=fields)
                writer.writeheader()
                writer.writerows(records[name])
                archive.writestr(f"baraka_seed/{name}.csv", output.getvalue())
        self.addCleanup(Path(path).unlink, missing_ok=True)
        return path

    def test_imports_records_without_demo_tracking_and_rejects_reimport(self):
        archive = self.create_archive()
        call_command(
            "import_shop_records",
            business=str(self.business.pk),
            archive=archive,
            today=date(2026, 12, 6),
            allow_sqlite=True,
        )

        product = Product.objects.get(business=self.business, sku="FS-001")
        sale = Sale.objects.get(business=self.business, sale_number="S-00001")
        self.assertEqual(product.barcode, "1234567890128")
        self.assertEqual(product.current_stock, 3)
        self.assertEqual(
            Category.objects.filter(business=self.business, name="Food & Staples").count(),
            1,
        )
        self.assertEqual(sale.customer, self.business.customers.get(name="Njeri Mwangi"))
        self.assertEqual(sale.sale_date.date(), date(2026, 12, 5))
        self.assertEqual(sale.amount_paid, Decimal("100.00"))
        self.assertEqual(SaleItem.objects.filter(sale=sale).count(), 1)
        self.assertEqual(Payment.objects.filter(sale=sale).count(), 1)
        self.assertFalse(DemoRecord.objects.filter(business=self.business).exists())

        with self.assertRaises(CommandError):
            call_command(
                "import_shop_records",
                business=str(self.business.pk),
                archive=archive,
                today=date(2026, 12, 6),
                allow_sqlite=True,
            )
        self.assertEqual(Sale.objects.filter(business=self.business).count(), 1)
