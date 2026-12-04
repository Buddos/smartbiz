from django import forms

from .models import Expense, ExpenseCategory, RecurringExpense


class ExpenseCategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ["name", "description", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "input-field"}),
            "description": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-checkbox"}),
        }


class ExpenseForm(forms.ModelForm):
    class Meta:
        model = Expense
        fields = ["amount", "category", "title", "payment_method", "expense_date", "notes", "receipt"]
        widgets = {
            "category": forms.Select(attrs={"class": "input-field"}),
            "title": forms.TextInput(attrs={"class": "input-field", "placeholder": "What was this expense for?"}),
            "amount": forms.NumberInput(attrs={
                "class": "input-field expense-amount-input",
                "step": "0.01",
                "min": 0.01,
                "autofocus": True,
                "inputmode": "decimal",
            }),
            "expense_date": forms.DateInput(attrs={"class": "input-field", "type": "date"}),
            "payment_method": forms.Select(attrs={"class": "input-field"}),
            "notes": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
            "receipt": forms.FileInput(attrs={"class": "input-field"}),
        }

    def __init__(self, *args, **kwargs):
        business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)
        if business:
            self.fields["category"].queryset = ExpenseCategory.objects.filter(
                business=business, is_active=True
            )


class RecurringExpenseForm(forms.ModelForm):
    class Meta:
        model = RecurringExpense
        fields = [
            "title",
            "category",
            "amount",
            "payment_method",
            "vendor",
            "frequency",
            "next_due_date",
            "notes",
        ]
        widgets = {
            "title": forms.TextInput(attrs={"class": "input-field"}),
            "category": forms.Select(attrs={"class": "input-field"}),
            "amount": forms.NumberInput(attrs={"class": "input-field", "step": "0.01", "min": 0}),
            "payment_method": forms.Select(attrs={"class": "input-field"}),
            "vendor": forms.TextInput(attrs={"class": "input-field"}),
            "frequency": forms.Select(attrs={"class": "input-field"}),
            "next_due_date": forms.DateInput(attrs={"class": "input-field", "type": "date"}),
            "notes": forms.Textarea(attrs={"class": "input-field", "rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        business = kwargs.pop("business", None)
        super().__init__(*args, **kwargs)
        if business:
            self.fields["category"].queryset = ExpenseCategory.objects.filter(
                business=business, is_active=True
            )
        self.fields["category"].required = False
