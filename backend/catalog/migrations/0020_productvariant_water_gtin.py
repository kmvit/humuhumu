from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0019_product_is_archived")]
    operations = [migrations.AddField(model_name="productvariant", name="water_gtin", field=models.CharField("GTIN маркированной воды", max_length=14, blank=True, default="", db_default="", validators=[RegexValidator(r"\A[0-9]{14}\Z", "Введите 14 цифр GTIN.")]))]
