import base64
import re
import zlib
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from businesses.models import Business
from products.models import Product
from sales.models import Sale, SaleItem


class InvoicePdfLayoutTests(TestCase):
    def test_long_product_names_wrap_across_pages_and_include_smartbiz_logo(self):
        business = Business.objects.create(
            name="Invoice Layout Shop",
            business_type="RETAIL",
            email="invoice-layout@example.com",
            phone_number="0700000192",
        )
        owner = User.objects.create_user(
            email="invoice-layout-owner@example.com",
            password="test",
            role="OWNER",
            business=business,
        )
        product = Product.objects.create(
            business=business,
            name="Very long packaged retail product",
            sku="PDF-001",
            purchase_price=Decimal("10.00"),
            selling_price=Decimal("20.00"),
            current_stock=100,
            created_by=owner,
        )
        sale = Sale.objects.create(
            business=business,
            sale_number="PDF-LAYOUT-001",
            customer_name="A customer with a long name that needs enough room to wrap",
            subtotal=Decimal("1600.00"),
            total=Decimal("1600.00"),
            amount_paid=Decimal("1600.00"),
            balance_due=Decimal("0.00"),
            payment_method="CASH",
            payment_status="PAID",
            order_status="COMPLETED",
        )
        for index in range(80):
            SaleItem.objects.create(
                sale=sale,
                product=product,
                product_name=(
                    f"LongProductName{index} with a lengthy descriptive name "
                    "that should wrap rather than overlap adjacent invoice columns"
                ),
                product_sku=product.sku,
                unit_price=Decimal("20.00"),
                cost_price=Decimal("10.00"),
                quantity=1,
            )
        self.client.force_login(owner)

        response = self.client.get(reverse("sales:invoice_pdf", args=[sale.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn(b"/Subtype /Image", response.content)
        text_streams = re.findall(
            rb"/Filter \[ /ASCII85Decode /FlateDecode \].*?stream\n(.*?)endstream",
            response.content,
            flags=re.DOTALL,
        )
        decoded_text = b"\n".join(
            zlib.decompress(
                base64.a85decode(stream.strip().removesuffix(b"~>"))
            )
            for stream in text_streams
        )
        self.assertIn(b"LongProductName0", decoded_text)
        self.assertGreaterEqual(len(re.findall(rb"/Type /Page\b", response.content)), 2)
