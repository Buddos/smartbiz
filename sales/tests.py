from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal

from accounts.models import User
from businesses.models import Business, BusinessSettings
from products.models import Product, ProductIdentificationRequest
from customers.models import Customer
from retail.models import RetailCreditDue

from .models import Sale, Payment


class SaleCreateFlowTests(TestCase):
	def test_staff_custom_scanned_item_is_saved_without_stock_product(self):
		business = Business.objects.create(
			name='Custom Item Shop',
			business_type='RETAIL',
			email='custom-item@example.com',
			phone_number='0700000051',
		)
		staff = User.objects.create_user(
			email='custom-item-staff@example.com',
			password='test',
			role='STAFF',
			business=business,
		)
		BusinessSettings.objects.create(
			business=business,
			accepted_payment_methods=['CASH'],
			vat_registered=True,
			tax_rate=16,
			tax_inclusive=False,
		)
		ProductIdentificationRequest.objects.create(
			business=business,
			requested_by=staff,
			gtin='06161104401675',
			name='Unknown chocolate',
		)
		self.client.force_login(staff)

		response = self.client.post(reverse('sales:create'), {
			'customer': '', 'customer_name': 'Walk-in Customer', 'customer_phone': '',
			'customer_email': '', 'payment_method': 'CASH', 'discount': '0',
			'transaction_code': '', 'notes': '',
			'sale_items-TOTAL_FORMS': '1', 'sale_items-INITIAL_FORMS': '0',
			'sale_items-MIN_NUM_FORMS': '1', 'sale_items-MAX_NUM_FORMS': '1000',
			'sale_items-0-product': 'Unknown chocolate',
			'sale_items-0-is_custom_item': 'on',
			'sale_items-0-custom_item_name': 'Unknown chocolate',
			'sale_items-0-custom_item_barcode': '6161104401675',
			'sale_items-0-quantity': '2',
			'sale_items-0-unit_price': '35',
		})

		sale = Sale.objects.get(business=business)
		item = sale.sale_items.get()
		self.assertRedirects(response, reverse('sales:detail', kwargs={'sale_id': sale.pk}))
		self.assertIsNone(item.product_id)
		self.assertEqual(item.product_name, 'Unknown chocolate')
		self.assertEqual(item.product_sku, '6161104401675')
		self.assertEqual(item.quantity, 2)
		self.assertEqual(item.total, Decimal('81.20'))

	def test_receipt_uses_saved_business_preferences(self):
		business = Business.objects.create(
			name='Receipt Retail Shop',
			business_type='RETAIL',
			email='receipt@example.com',
			phone_number='0700000043',
			currency='USD',
		)
		owner = User.objects.create_user(email='receipt-owner@example.com', password='test', role='OWNER', business=business)
		settings = BusinessSettings.objects.create(
			business=business,
			receipt_header='Thank you from our shop',
			receipt_footer='Come back soon',
			receipt_show_logo=False,
			receipt_paper_size='58mm',
		)
		sale = Sale.objects.create(
			business=business,
			created_by=owner,
			subtotal=100,
			total=100,
			amount_paid=100,
			balance_due=0,
			payment_method='CASH',
		)
		payment = Payment.objects.create(
			sale=sale,
			business=business,
			amount=100,
			payment_method='CASH',
			payment_status='COMPLETED',
			created_by=owner,
		)
		self.client.force_login(owner)

		response = self.client.get(reverse('sales:receipt', kwargs={'payment_id': payment.id}))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, settings.receipt_header)
		self.assertContains(response, settings.receipt_footer)
		self.assertContains(response, 'USD 100.00')

	def test_business_tax_settings_are_applied_to_taxable_sale_items(self):
		business = Business.objects.create(
			name='Tax Retail Shop',
			business_type='RETAIL',
			email='tax@example.com',
			phone_number='0700000040',
		)
		owner = User.objects.create_user(email='tax-owner@example.com', password='test', role='OWNER', business=business)
		taxable = Product.objects.create(
			business=business, name='Taxable item', sku='TAX-001',
			selling_price=100, current_stock=5, is_taxable=True, created_by=owner,
		)
		exempt = Product.objects.create(
			business=business, name='Exempt item', sku='TAX-002',
			selling_price=50, current_stock=5, is_taxable=False, created_by=owner,
		)
		BusinessSettings.objects.create(
			business=business,
			accepted_payment_methods=['CASH'],
			vat_registered=True,
			tax_rate=16,
			tax_inclusive=False,
		)
		self.client.force_login(owner)

		response = self.client.post(reverse('sales:create'), {
			'customer': '', 'customer_name': 'Walk-in Customer', 'customer_phone': '',
			'customer_email': '', 'payment_method': 'CASH', 'discount': '10',
			'transaction_code': '', 'notes': '',
			'sale_items-TOTAL_FORMS': '2', 'sale_items-INITIAL_FORMS': '0',
			'sale_items-MIN_NUM_FORMS': '1', 'sale_items-MAX_NUM_FORMS': '1000',
			'sale_items-0-product': taxable.name, 'sale_items-0-quantity': '1',
			'sale_items-0-unit_price': '100',
			'sale_items-1-product': exempt.name, 'sale_items-1-quantity': '1',
			'sale_items-1-unit_price': '50',
		})

		sale = Sale.objects.get(business=business)
		self.assertRedirects(response, reverse('sales:detail', kwargs={'sale_id': sale.id}))
		self.assertEqual(sale.tax, Decimal('14.93'))
		self.assertEqual(sale.total, Decimal('154.93'))
		self.assertEqual(sale.sale_items.get(product=taxable).tax_rate, 16)
		self.assertEqual(sale.sale_items.get(product=exempt).tax_rate, 0)

	def test_staff_cannot_exceed_business_discount_approval_limit(self):
		business = Business.objects.create(
			name='Discount Retail Shop',
			business_type='RETAIL',
			email='discount@example.com',
			phone_number='0700000041',
		)
		staff = User.objects.create_user(email='discount-staff@example.com', password='test', role='STAFF', business=business)
		product = Product.objects.create(
			business=business, name='Item', sku='DISC-001',
			selling_price=100, current_stock=5, created_by=staff,
		)
		BusinessSettings.objects.create(
			business=business,
			accepted_payment_methods=['CASH'],
			discount_approval_limit=10,
		)
		self.client.force_login(staff)

		response = self.client.post(reverse('sales:create'), {
			'customer': '', 'customer_name': 'Walk-in Customer', 'customer_phone': '',
			'customer_email': '', 'payment_method': 'CASH', 'discount': '11',
			'transaction_code': '', 'notes': '',
			'sale_items-TOTAL_FORMS': '1', 'sale_items-INITIAL_FORMS': '0',
			'sale_items-MIN_NUM_FORMS': '1', 'sale_items-MAX_NUM_FORMS': '1000',
			'sale_items-0-product': product.name, 'sale_items-0-quantity': '1',
			'sale_items-0-unit_price': '100',
		})

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'approval limit')
		self.assertFalse(Sale.objects.filter(business=business).exists())

	def test_out_of_stock_sales_follow_business_setting_and_payment_methods_are_enforced(self):
		business = Business.objects.create(
			name='Stock Policy Shop',
			business_type='RETAIL',
			email='stock-policy@example.com',
			phone_number='0700000042',
		)
		owner = User.objects.create_user(email='stock-owner@example.com', password='test', role='OWNER', business=business)
		product = Product.objects.create(
			business=business, name='Empty product', sku='EMPTY-001',
			selling_price=100, current_stock=0, created_by=owner,
		)
		BusinessSettings.objects.create(
			business=business,
			accepted_payment_methods=['CASH'],
			allow_out_of_stock_sales=False,
		)
		self.client.force_login(owner)
		payload = {
			'customer': '', 'customer_name': 'Walk-in Customer', 'customer_phone': '',
			'customer_email': '', 'payment_method': 'CASH', 'discount': '0',
			'transaction_code': '', 'notes': '',
			'sale_items-TOTAL_FORMS': '1', 'sale_items-INITIAL_FORMS': '0',
			'sale_items-MIN_NUM_FORMS': '1', 'sale_items-MAX_NUM_FORMS': '1000',
			'sale_items-0-product': product.name, 'sale_items-0-quantity': '1',
			'sale_items-0-unit_price': '100',
		}

		blocked = self.client.post(reverse('sales:create'), payload)
		self.assertEqual(blocked.status_code, 200)
		self.assertContains(blocked, 'Only 0 unit(s) remain')
		self.assertFalse(Sale.objects.filter(business=business).exists())

		settings = business.settings
		settings.allow_out_of_stock_sales = True
		settings.save()
		payload['payment_method'] = 'M-PESA'
		disabled_method = self.client.post(reverse('sales:create'), payload)
		self.assertEqual(disabled_method.status_code, 200)
		self.assertFalse(Sale.objects.filter(business=business).exists())

		payload['payment_method'] = 'CASH'
		allowed = self.client.post(reverse('sales:create'), payload)
		sale = Sale.objects.get(business=business)
		self.assertRedirects(allowed, reverse('sales:detail', kwargs={'sale_id': sale.id}))

	def test_valid_sale_saves_and_redirects_to_detail(self):
		business = Business.objects.create(
			name='Test Retail Shop',
			business_type='RETAIL',
			email='shop@example.com',
			phone_number='0700000000',
		)
		user = User.objects.create_user(
			email='owner@example.com',
			password='test-password',
			first_name='Test',
			last_name='Owner',
			role='OWNER',
			business=business,
		)
		product = Product.objects.create(
			business=business,
			name='Test Product',
			sku='TEST-001',
			selling_price=100,
			current_stock=10,
			created_by=user,
		)
		self.client.force_login(user)

		response = self.client.post(reverse('sales:create'), {
			'customer': '',
			'customer_name': 'Walk-in Customer',
			'customer_phone': '',
			'customer_email': '',
			'payment_method': 'CASH',
			'discount': '0',
			'transaction_code': 'TEST-CASH-001',
			'notes': '',
			'sale_items-TOTAL_FORMS': '1',
			'sale_items-INITIAL_FORMS': '0',
			'sale_items-MIN_NUM_FORMS': '1',
			'sale_items-MAX_NUM_FORMS': '1000',
			'sale_items-0-product': product.name,
			'sale_items-0-quantity': '1',
			'sale_items-0-unit_price': '100',
		})

		sale = Sale.objects.get(business=business)

		self.assertRedirects(response, reverse('sales:detail', kwargs={'sale_id': sale.id}))
		self.assertEqual(sale.sale_items.count(), 1)
		self.assertEqual(sale.metadata['transaction_code'], 'TEST-CASH-001')
		self.assertEqual(product.__class__.objects.get(pk=product.pk).current_stock, 9)

	def test_pos_template_renders_fast_checkout_and_hides_cost_for_staff(self):
		business=Business.objects.create(name="POS Retail",business_type="RETAIL",email="pos@example.com",phone_number="0700000100")
		staff=User.objects.create_user(email="pos-staff@example.com",password="test",role="STAFF",business=business)
		product=Product.objects.create(business=business,name="Fresh Fri Oil",sku="FS-004",purchase_price=300,selling_price=335,current_stock=0,created_by=staff)
		self.client.force_login(staff)
		response=self.client.get(reverse("sales:create"))
		self.assertEqual(response.status_code,200)
		self.assertContains(response,"Frequently sold")
		self.assertContains(response,"Charge")
		self.assertContains(response,"Completing sale")
		self.assertContains(response,"Fresh Fri Oil")
		self.assertContains(response,'data-barcode-scanner')
fo		self.assertContains(response,'data-pos-quick-add')
		self.assertContains(response,'data-quick-request')
		self.assertContains(response,'data-not-found-message')
		self.assertContains(response,"Add product")
		self.assertContains(response,"Scan with camera (F4)")
		self.assertNotContains(response,"Focus mode")
		self.assertNotContains(response,"Keyboard shortcuts")
		self.assertNotContains(response,"hold-sale")
		self.assertNotContains(response,"resume-sale")
		self.assertNotContains(response,"Buying price")

	def test_split_payments_update_balance_and_keep_stock_logic(self):
		business=Business.objects.create(name="Split Retail",business_type="RETAIL",email="split@example.com",phone_number="0700000200")
		owner=User.objects.create_user(email="split-owner@example.com",password="test",role="OWNER",business=business)
		product=Product.objects.create(business=business,name="Sugar",sku="FS-002",selling_price="195",purchase_price="172",current_stock=6,created_by=owner)
		self.client.force_login(owner)
		response=self.client.post(reverse("sales:create"),{
			"customer":"","customer_name":"Walk-in Customer","customer_phone":"","customer_email":"",
			"payment_method":"CASH","discount":"0","notes":"","split_payments":
				'[{"method":"CASH","amount":"100"},{"method":"M-PESA","amount":"95","reference":"SPLIT1"}]',
			"sale_items-TOTAL_FORMS":"1","sale_items-INITIAL_FORMS":"0","sale_items-MIN_NUM_FORMS":"1","sale_items-MAX_NUM_FORMS":"1000",
			"sale_items-0-product":"Sugar","sale_items-0-quantity":"1","sale_items-0-unit_price":"195",
		})
		sale=Sale.objects.get(business=business)
		self.assertRedirects(response, reverse("sales:detail",kwargs={"sale_id":sale.id}))
		self.assertEqual(Payment.objects.filter(sale=sale).count(),2)
		self.assertEqual(sale.amount_paid,sale.total)
		product.refresh_from_db()
		self.assertEqual(product.current_stock,5)

	def test_credit_limit_and_overdue_balance_warn_and_block(self):
		business=Business.objects.create(name="Credit Retail",business_type="RETAIL",email="credit@example.com",phone_number="0700000300")
		owner=User.objects.create_user(email="credit-owner@example.com",password="test",role="OWNER",business=business)
		customer=Customer.objects.create(business=business,name="Mercy Wambui",phone="0700000004",credit_limit="100")
		product=Product.objects.create(business=business,name="Milk",sku="BV-002",selling_price="70",purchase_price="58",current_stock=9,created_by=owner)
		existing=Sale.objects.create(business=business,customer=customer,customer_name=customer.name,payment_method="CREDIT",subtotal=80,tax=0,discount=0,total=80,amount_paid=0,balance_due=80,created_by=owner)
		RetailCreditDue.objects.create(business=business,sale=existing,due_date=timezone.localdate()-timedelta(days=1))
		self.client.force_login(owner)
		response=self.client.post(reverse("sales:create"),{
			"customer":str(customer.id),"customer_name":customer.name,"customer_phone":customer.phone,"customer_email":"",
			"payment_method":"CREDIT","discount":"0","notes":"","credit_due_days":"7",
			"sale_items-TOTAL_FORMS":"1","sale_items-INITIAL_FORMS":"0","sale_items-MIN_NUM_FORMS":"1","sale_items-MAX_NUM_FORMS":"1000",
			"sale_items-0-product":"Milk","sale_items-0-quantity":"1","sale_items-0-unit_price":"70",
		})
		self.assertEqual(response.status_code,200)
		self.assertContains(response,"Credit limit exceeded")
		self.assertEqual(Sale.objects.filter(business=business).count(),1)


class SalesListAndDetailTests(TestCase):
	def setUp(self):
		self.business=Business.objects.create(name="Sales UI Shop",business_type="RETAIL",email="sales-ui@example.com")
		self.owner=User.objects.create_user(email="sales-ui-owner@example.com",password="test",role="OWNER",business=self.business)
		self.staff=User.objects.create_user(email="sales-ui-staff@example.com",password="test",role="STAFF",business=self.business)
		self.accountant=User.objects.create_user(email="sales-ui-accountant@example.com",password="test",role="ACCOUNTANT",business=self.business)
		self.customer=Customer.objects.create(business=self.business,name="Amina Hassan",phone="0700000003",credit_limit="8000")
		self.sale=Sale.objects.create(
			business=self.business,created_by=self.owner,customer=self.customer,
			customer_name=self.customer.name,customer_phone=self.customer.phone,
			subtotal=100,tax=0,discount=0,total=100,amount_paid=20,balance_due=80,
			payment_method="CREDIT",payment_status="PARTIAL",order_status="COMPLETED",
		)
		self.staff_sale=Sale.objects.create(
			business=self.business,created_by=self.staff,
			customer_name="Walk-in",subtotal=50,tax=0,discount=0,total=50,
			amount_paid=50,balance_due=0,payment_method="CASH",
			payment_status="PAID",order_status="COMPLETED",
		)

	def test_filtered_totals_and_credit_tab_exclude_refunds(self):
		refund=Sale.objects.create(
			business=self.business,created_by=self.owner,
			customer_name="Refund Customer",subtotal=200,tax=0,discount=0,total=200,
			amount_paid=0,balance_due=0,payment_method="CASH",
			payment_status="REFUNDED",order_status="COMPLETED",
		)
		cancelled=Sale.objects.create(
			business=self.business,created_by=self.owner,
			customer_name="Cancelled Customer",subtotal=300,tax=0,discount=0,total=300,
			amount_paid=0,balance_due=0,payment_method="CASH",
			payment_status="REFUNDED",order_status="CANCELLED",
		)
		Payment.objects.create(sale=refund,business=self.business,amount=200,payment_method="CASH",payment_status="REFUNDED")
		Payment.objects.create(sale=cancelled,business=self.business,amount=300,payment_method="CASH",payment_status="REFUNDED")
		self.client.force_login(self.owner)

		response=self.client.get(reverse("sales:list"),{"tab":"unpaid","period":"month"})
		self.assertEqual(response.status_code,200)
		self.assertContains(response,self.sale.sale_number)
		self.assertContains(response,"Amina Hassan")
		context=response.context
		self.assertEqual(context["stats"]["total_revenue"],100)
		self.assertEqual(context["stats"]["outstanding"],80)

		refund_response=self.client.get(reverse("sales:list"),{"tab":"refunds","period":"month"})
		self.assertContains(refund_response,"Refunds")
		self.assertContains(refund_response,refund.sale_number)

		cancel_response=self.client.get(reverse("sales:list"),{"tab":"cancelled","period":"month"})
		self.assertContains(cancel_response,cancelled.sale_number)

	def test_staff_is_scoped_to_owned_sales_and_accountant_is_readonly(self):
		self.client.force_login(self.staff)
		response=self.client.get(reverse("sales:list"))
		self.assertContains(response,self.staff_sale.sale_number)
		self.assertNotContains(response,self.sale.sale_number)

		detail=self.client.get(reverse("sales:detail",args=[self.sale.id]))
		self.assertEqual(detail.status_code,404)

		self.client.force_login(self.accountant)
		list_response=self.client.get(reverse("sales:list"))
		self.assertEqual(list_response.status_code,200)
		detail_response=self.client.get(reverse("sales:detail",args=[self.sale.id]))
		self.assertEqual(detail_response.status_code,200)
		self.assertNotContains(detail_response,"Record payment")
		self.assertNotContains(detail_response,"Cancel sale")

	def test_invoice_share_uses_png_file_without_sharing_a_link(self):
		self.client.force_login(self.owner)
		response = self.client.get(reverse("sales:detail", args=[self.sale.id]))

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, "Share invoice image")
		self.assertContains(
			response,
			"navigator.share({ title: invoice.dataset.invoiceNumber, files: [file] })",
		)
		self.assertContains(response, "download.download = filename")
		self.assertNotContains(response, "url: window.location.href")

	def test_cancel_requires_reason_manager_and_uses_audit_log(self):
		self.client.force_login(self.staff)
		response=self.client.post(reverse("sales:cancel",args=[self.staff_sale.id]),{"reason":"","restock":"yes"})
		self.assertEqual(response.status_code,403)

		self.client.force_login(self.owner)
		response=self.client.post(reverse("sales:cancel",args=[self.staff_sale.id]),{"reason":"","restock":"yes"})
		self.assertEqual(response.status_code,400)
		response=self.client.post(reverse("sales:cancel",args=[self.staff_sale.id]),{"reason":"Wrong item","restock":"yes"})
		self.assertEqual(response.status_code,200)
		self.staff_sale.refresh_from_db()
		self.assertEqual(self.staff_sale.order_status,"CANCELLED")
		self.assertEqual(self.staff_sale.payment_status,"REFUNDED")

	def test_detail_and_cancel_are_tenant_isolated(self):
		other_business=Business.objects.create(name="Private Sales",business_type="RETAIL",email="private-sales@example.com")
		other_owner=User.objects.create_user(email="private-sales-owner@example.com",password="test",role="OWNER",business=other_business)
		other_sale=Sale.objects.create(
			business=other_business,created_by=other_owner,customer_name="Private",
			sale_number="PRIVATE-TENANT-001",
			subtotal=999,tax=0,discount=0,total=999,amount_paid=999,balance_due=0,
			payment_method="CASH",payment_status="PAID",order_status="COMPLETED",
		)
		self.client.force_login(self.owner)
		detail=self.client.get(reverse("sales:detail",args=[other_sale.id]))
		self.assertEqual(detail.status_code,404)
		cancel=self.client.post(reverse("sales:cancel",args=[other_sale.id]),{"reason":"Test","restock":"yes"})
		self.assertEqual(cancel.status_code,404)
