from django import forms
from django.forms import inlineformset_factory
from django.db.models import Q
from customers.models import Customer
from .models import Sale, SaleItem, Payment, Return
from products.models import Product

class SaleForm(forms.ModelForm):
    """Form for creating/editing sales."""
    
    class Meta:
        model = Sale
        fields = [
            'customer', 'customer_name', 'customer_phone', 'customer_email',
            'payment_method', 'discount', 'notes',
        ]
        widgets = {
            'customer': forms.Select(attrs={'class': 'input-field'}),
            'customer_name': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Walk-in Customer'}),
            'customer_phone': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Phone number'}),
            'customer_email': forms.EmailInput(attrs={'class': 'input-field', 'placeholder': 'Email address'}),
            'payment_method': forms.Select(attrs={'class': 'input-field'}),
            'discount': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01', 'min': 0}),
            'notes': forms.Textarea(attrs={'class': 'input-field', 'rows': 2, 'placeholder': 'Additional notes'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.business = kwargs.pop('business', None)
        super().__init__(*args, **kwargs)

        if self.business:
            self.fields['transaction_code'] = forms.CharField(required=False, label='M-Pesa / transaction code', widget=forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Optional reconciliation code'}))
            self.fields['customer'].queryset = Customer.objects.filter(
                business=self.business,
                is_active=True
            )
            self.fields['customer'].label_from_instance = lambda customer: (
                f"{customer.name} - {customer.phone or 'No phone'}"
                f" - {customer.email or 'No email'}"
            )
            accepted_methods = getattr(
                getattr(self.business, "settings", None),
                "accepted_payment_methods",
                [],
            )
            if accepted_methods and self.instance._state.adding:
                self.fields["payment_method"].choices = [
                    choice for choice in Sale.PAYMENT_METHOD_CHOICES
                    if choice[0] in accepted_methods
                ]
                current = self.initial.get("payment_method", "CASH")
                if current not in accepted_methods:
                    self.initial["payment_method"] = accepted_methods[0]

    def clean(self):
        cleaned_data = super().clean()
        if (
            self.business
            and cleaned_data.get('payment_method') == 'CREDIT'
            and not cleaned_data.get('customer')
        ):
            self.add_error('customer', 'Select a saved customer for a credit sale.')
        return cleaned_data

class SaleItemForm(forms.ModelForm):
    """Form for sale items."""

    is_custom_item = forms.BooleanField(required=False, widget=forms.HiddenInput())
    custom_item_name = forms.CharField(required=False, max_length=200, widget=forms.HiddenInput())
    custom_item_barcode = forms.CharField(required=False, max_length=50, widget=forms.HiddenInput())

    product = forms.CharField(
        label='Product name',
        widget=forms.TextInput(attrs={
            'class': 'input-field product-name-input',
            'placeholder': 'Enter product name',
            'autocomplete': 'off',
        }),
    )
    
    class Meta:
        model = SaleItem
        fields = ['product', 'quantity', 'unit_price']
        widgets = {
            'product': forms.Select(attrs={'class': 'input-field product-select'}),
            'quantity': forms.NumberInput(attrs={'class': 'input-field', 'min': 1, 'value': 1}),
            'unit_price': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01', 'min': 0}),
        }
    
    def __init__(self, *args, **kwargs):
        self.business = kwargs.pop('business', None)
        super().__init__(*args, **kwargs)
        
        if self.business:
            self.product_queryset = Product.objects.filter(
                business=self.business,
                is_active=True,
            )

    def clean_product(self):
        product_name = self.cleaned_data.get('product', '').strip()
        custom_key = f'{self.prefix}-is_custom_item'
        if self.data.get(custom_key) in {'1', 'true', 'on'}:
            return None
        if not self.business:
            raise forms.ValidationError('A business is required to select a product.')
        product = self.product_queryset.filter(
            Q(name__iexact=product_name) | Q(sku__iexact=product_name)
        ).first()
        if not product:
            raise forms.ValidationError('Enter the exact name or SKU of an active product in your catalog.')
        return product

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('is_custom_item') and not cleaned_data.get('custom_item_name', '').strip():
            self.add_error('custom_item_name', 'A name is required for a custom sale item.')
        return cleaned_data

class BaseSaleItemFormSet(forms.BaseInlineFormSet):
    def __init__(self, *args, **kwargs):
        self.business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["business"] = self.business
        return kwargs


SaleItemFormSet = inlineformset_factory(
    Sale,
    SaleItem,
    form=SaleItemForm,
    formset=BaseSaleItemFormSet,
    extra=1,
    can_delete=True,
    min_num=1,
    validate_min=True,
)

class PaymentForm(forms.ModelForm):
    """Form for processing payments."""
    
    class Meta:
        model = Payment
        fields = ['amount', 'payment_method', 'mpesa_phone', 'reference_number', 'notes']
        widgets = {
            'amount': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01', 'min': 0}),
            'payment_method': forms.Select(attrs={'class': 'input-field'}),
            'mpesa_phone': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'M-PESA phone number'}),
            'reference_number': forms.TextInput(attrs={'class': 'input-field', 'placeholder': 'Reference number'}),
            'notes': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
        }
    
    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount <= 0:
            raise forms.ValidationError('Amount must be greater than zero.')
        return amount

class ReturnForm(forms.ModelForm):
    """Form for processing returns."""
    
    class Meta:
        model = Return
        fields = ['items', 'refund_amount', 'restocking_fee', 'reason', 'notes']
        widgets = {
            'items': forms.Textarea(attrs={'class': 'input-field', 'rows': 3, 'placeholder': 'JSON format: {"product_id": quantity}'}),
            'refund_amount': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01', 'min': 0}),
            'restocking_fee': forms.NumberInput(attrs={'class': 'input-field', 'step': '0.01', 'min': 0}),
            'reason': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
            'notes': forms.Textarea(attrs={'class': 'input-field', 'rows': 2}),
        }

class SaleSearchForm(forms.Form):
    """Form for searching/filtering sales."""
    
    search = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'input-field',
            'placeholder': 'Search by invoice number, customer...',
        })
    )
    date_from = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'input-field', 'type': 'date'})
    )
    date_to = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'input-field', 'type': 'date'})
    )
    payment_status = forms.ChoiceField(
        choices=[('', 'All Status')] + Sale.PAYMENT_STATUS_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'input-field'})
    )
    payment_method = forms.ChoiceField(
        choices=[('', 'All Methods')] + Sale.PAYMENT_METHOD_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'input-field'})
    )
    min_amount = forms.DecimalField(
        required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={'class': 'input-field', 'placeholder': 'Min'})
    )
    max_amount = forms.DecimalField(
        required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={'class': 'input-field', 'placeholder': 'Max'})
    )