import azure.functions as func

from src.functions.func_main import bp as func_main_bp
from src.functions.bridge_invoice import bp as bridge_invoice_bp
from src.functions.ingest_contract import bp as ingest_contract_bp
from src.functions.ingest_service_order import bp as ingest_service_order_bp
from src.functions.publish_anomaly import bp as publish_anomaly_bp
from src.functions.detect_invoice_anomalies import bp as detect_invoice_anomalies_bp
from src.functions.bridge_sof import bp as bridge_sof_bp
from src.functions.sof_consumer import bp as sof_consumer_bp
from src.functions.sof_consumer_result import bp as sof_consumer_result_bp
from src.functions.sof_analysis import bp as sof_analysis_bp
from src.functions.sof_pdf_json_trigger import bp as sof_pdf_json_trigger_bp
from src.functions.ingest_inventory import bp as ingest_inventory_bp
from src.functions.bridge_inventory import bp as bridge_inventory_bp
from src.functions.bridge_inventory_cosmos import bp as bridge_inventory_cosmos_bp
from src.functions.bridge_service_orders_cosmos import bp as bridge_service_orders_cosmos_bp
from src.functions.contract_store_scan import bp as contract_store_scan_bp
from src.functions.upload_orderform import bp as upload_orderform_bp
from src.functions.ingest_usac import bp as ingest_usac_bp
from src.functions.bridge_usac import bp as bridge_usac_bp
from src.functions.historical_line_item_scan import bp as historical_line_item_scan_bp
from src.functions.historical_outbox_publisher import bp as historical_outbox_publisher_bp

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

app.register_functions(func_main_bp)
app.register_functions(bridge_invoice_bp)
app.register_functions(ingest_contract_bp)
app.register_functions(ingest_service_order_bp)
app.register_functions(publish_anomaly_bp)
app.register_functions(detect_invoice_anomalies_bp)
app.register_functions(bridge_sof_bp)
app.register_functions(sof_consumer_bp)
app.register_functions(sof_consumer_result_bp)
app.register_functions(sof_analysis_bp)
app.register_functions(sof_pdf_json_trigger_bp)
app.register_functions(ingest_inventory_bp)
app.register_functions(bridge_inventory_bp)
app.register_functions(bridge_inventory_cosmos_bp)
app.register_functions(bridge_service_orders_cosmos_bp)
app.register_functions(contract_store_scan_bp)
app.register_functions(upload_orderform_bp)
app.register_functions(ingest_usac_bp)
app.register_functions(bridge_usac_bp)
app.register_functions(historical_line_item_scan_bp)
app.register_functions(historical_outbox_publisher_bp)
