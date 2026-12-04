from django import forms

from .models import Category, Product


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "description", "parent"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "input-field"}),
            "description": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "parent": forms.Select(attrs={"class": "input-field"}),
        }

    def __init__(self, *args, **kwargs):
        business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)
        if business:
            qs = Category.objects.filter(business=business)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            self.fields["parent"].queryset = qs
            self.fields["parent"].required = False


class ProductForm(forms.ModelForm):
    duplicate_barcode_product = None
    lead_time_days = forms.IntegerField(required=False, min_value=0, initial=0)
    variants = forms.CharField(required=False, widget=forms.Textarea(attrs={"class": "input-field", "rows": 2}))

    class Meta:
        model = Product
        fields = [
            "name", "sku", "barcode", "category", "purchase_price", "selling_price",
            "discount_price", "unit", "current_stock", "minimum_stock",
            "maximum_stock", "reorder_level", "reorder_quantity", "supplier_name",
            "supplier_contact", "supplier_notes", "description", "image", "is_active",
            "is_taxable", "lead_time_days", "variants",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "input-field"}),
            "sku": forms.TextInput(attrs={"class": "input-field"}),
            "barcode": forms.TextInput(attrs={"class": "input-field"}),
            "category": forms.Select(attrs={"class": "input-field"}),
            "purchase_price": forms.NumberInput(attrs={"class": "input-field", "step": "0.01"}),
            "selling_price": forms.NumberInput(attrs={"class": "input-field", "step": "0.01"}),
            "discount_price": forms.NumberInput(attrs={"class": "input-field", "step": "0.01"}),
            "unit": forms.Select(attrs={"class": "input-field"}),
            "current_stock": forms.NumberInput(attrs={"class": "input-field", "min": 0}),
            "minimum_stock": forms.NumberInput(attrs={"class": "input-field", "min": 0}),
            "maximum_stock": forms.NumberInput(attrs={"class": "input-field", "min": 0}),
            "reorder_level": forms.NumberInput(attrs={"class": "input-field", "min": 0}),
            "reorder_quantity": forms.NumberInput(attrs={"class": "input-field", "min": 1}),
            "supplier_name": forms.TextInput(attrs={"class": "input-field"}),
            "supplier_contact": forms.TextInput(attrs={"class": "input-field"}),
            "supplier_notes": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "description": forms.Textarea(attrs={"class": "input-field", "rows": 3}),
            "image": forms.FileInput(attrs={"class": "input-field"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-checkbox"}),
            "is_taxable": forms.CheckboxInput(attrs={"class": "form-checkbox"}),
        }

    def __init__(self, *args, **kwargs):
        business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)
        self.business = business
        self.fields["sku"].required = False
        if self.instance and self.instance.pk:
            metadata = self.instance.metadata or {}
            self.fields["lead_time_days"].initial = metadata.get("lead_time_days", 0)
            self.fields["variants"].initial = metadata.get("variants", "")
        if business:
            self.fields["category"].queryset = Category.objects.filter(business=business, is_active=True)
            self.fields["category"].required = False

    def clean_barcode(self):
        barcode = self.cleaned_data.get("barcode", "").strip()
        if not barcode or not self.business:
            return barcode

        duplicates = Product.objects.filter(business=self.business, barcode=barcode)
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        self.duplicate_barcode_product = duplicates.first()
        if self.duplicate_barcode_product:
            raise forms.ValidationError(
                f'This barcode is already assigned to "{self.duplicate_barcode_product.name}".'
            )
        return barcode

    def clean(self):
        cleaned_data = super().clean()
        purchase_price = cleaned_data.get("purchase_price")
        selling_price = cleaned_data.get("selling_price")
        if purchase_price is not None and selling_price is not None and selling_price < purchase_price:
            self.add_error(
                "selling_price",
                "Warning: the selling price is below the buying price.",
            )

        minimum_stock = cleaned_data.get("minimum_stock")
        maximum_stock = cleaned_data.get("maximum_stock")
        if minimum_stock is not None and maximum_stock is not None and maximum_stock < minimum_stock:
            self.add_error(
                "maximum_stock",
                "Maximum stock cannot be lower than minimum stock.",
            )
        return cleaned_data


class ProductSearchForm(forms.Form):
    search = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "input-field", "placeholder": "Name, SKU, barcode..."}),
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "input-field"}),
    )
    status = forms.ChoiceField(
        choices=[("", "All status")] + list(Product.STATUS_CHOICES),
        required=False,
        widget=forms.Select(attrs={"class": "input-field"}),
    )
    low_stock = forms.BooleanField(required=False)
    stock_status = forms.ChoiceField(
        required=False,
        choices=[
            ("", "All stock"),
            ("IN_STOCK", "In stock"),
            ("LOW", "Low stock"),
            ("OUT", "Out of stock"),
        ],
        widget=forms.Select(attrs={"class": "input-field"}),
    )
    active = forms.ChoiceField(
        required=False,
        choices=[
            ("", "All active status"),
            ("ACTIVE", "Active"),
            ("INACTIVE", "Inactive"),
        ],
        widget=forms.Select(attrs={"class": "input-field"}),
    )
    sort_by = forms.ChoiceField(
        required=False,
        choices=[
            ("", "Name"),
            ("-created_at", "Newest"),
            ("current_stock", "Stock (low first)"),
            ("-current_stock", "Stock (high first)"),
            ("selling_price", "Price"),
        ],
        widget=forms.Select(attrs={"class": "input-field"}),
    )

    def __init__(self, *args, **kwargs):
        business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)
        if business:
            self.fields["category"].queryset = Category.objects.filter(business=business)


class ProductBulkUploadForm(forms.Form):
    csv_file = forms.FileField(widget=forms.FileInput(attrs={"class": "input-field", "accept": ".csv"}))
