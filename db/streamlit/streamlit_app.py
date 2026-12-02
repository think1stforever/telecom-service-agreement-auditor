import streamlit as st
import plotly.express as px
from snowflake.snowpark.context import get_active_session

st.set_page_config(
    page_title="Service Agreement Anomaly Dashboard",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
    .block-container { padding-top: 1rem; }
    .metric-card { background: #1e1e2e; border-radius: 8px; padding: 1.2rem; border-left: 4px solid; }
    .metric-card.high { border-color: #f44336; }
    .metric-card.medium { border-color: #ff9800; }
    .metric-card.low { border-color: #4caf50; }
</style>
""", unsafe_allow_html=True)

DB = "TELECOM_AUDIT_DB_DEV"
SCHEMA = "SERVICE_AGREEMENTS"


@st.cache_data(ttl=300)
def load_anomalies():
    session = get_active_session()
    df = session.sql(f"""
        SELECT
            ANOMALY_ID, INVOICE_ID, SO_ID, CONTRACT_ID, CHARGE_ID,
            SERVICE_INSTANCE_ID, ANOMALY_TYPE, SEVERITY, DESCRIPTION,
            INVOICE_AMOUNT, EXPECTED_AMOUNT, DELTA_PCT,
            DETECTION_METHOD, STATUS, DETECTED_AT
        FROM {DB}.{SCHEMA}.ANOMALIES
        ORDER BY DETECTED_AT DESC
    """).to_pandas()
    return df


@st.cache_data(ttl=300)
def load_circuit_master():
    session = get_active_session()
    df = session.sql(f"""
        SELECT
            CIRCUIT_ID, VENDOR_SERVICE_ID, IN_INVENTORY, IN_INVOICE, IN_SOF_XREF,
            INVENTORY_STATUS, INVENTORY_MRC, A_LOCATION_ADDRESS, SO_NUMBER
        FROM {DB}.{SCHEMA}.V_CIRCUIT_MASTER
    """).to_pandas()
    return df


@st.cache_data(ttl=300)
def load_invoice_lines():
    session = get_active_session()
    df = session.sql(f"""
        SELECT
            CIRCUIT_ID, VENDOR_SERVICE_ID, LINE_ID, INVOICE_NUMBER, INVOICE_DATE,
            DESCRIPTION, AMOUNT, SERVICE_CATEGORY, SHIP_TO_LOCATION, VENDOR_NAME
        FROM {DB}.{SCHEMA}.V_INVOICE_LINE
    """).to_pandas()
    return df


def render_summary(df):
    st.header("Anomaly Summary")

    total = len(df)
    total_at_risk = df["INVOICE_AMOUNT"].sum()
    high = len(df[df["SEVERITY"] == "HIGH"])
    medium = len(df[df["SEVERITY"] == "MEDIUM"])

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Anomalies", total)
    c2.metric("Total $ at Risk", f"${total_at_risk:,.0f}")
    c3.metric("HIGH Severity", high)
    c4.metric("MEDIUM Severity", medium)

    st.divider()

    col_left, col_right = st.columns(2)

    with col_left:
        by_type = df.groupby("ANOMALY_TYPE").agg(
            count=("ANOMALY_ID", "count"),
            total_amount=("INVOICE_AMOUNT", "sum")
        ).reset_index()
        fig = px.bar(
            by_type, x="ANOMALY_TYPE", y="total_amount",
            color="ANOMALY_TYPE", text="count",
            title="$ at Risk by Anomaly Type",
            labels={"total_amount": "Invoice Amount ($)", "ANOMALY_TYPE": "Type"}
        )
        fig.update_layout(showlegend=False)
        st.plotly_chart(fig, use_container_width=True)

    with col_right:
        by_sev = df.groupby("SEVERITY").agg(
            count=("ANOMALY_ID", "count"),
            total_amount=("INVOICE_AMOUNT", "sum")
        ).reset_index()
        fig = px.pie(
            by_sev, names="SEVERITY", values="total_amount",
            title="$ Distribution by Severity",
            color="SEVERITY",
            color_discrete_map={"HIGH": "#f44336", "MEDIUM": "#ff9800", "LOW": "#4caf50"}
        )
        st.plotly_chart(fig, use_container_width=True)


def render_detail_table(df):
    st.header("Anomaly Details")

    col1, col2, col3 = st.columns(3)
    with col1:
        type_filter = st.multiselect(
            "Anomaly Type", options=sorted(df["ANOMALY_TYPE"].unique()), default=[]
        )
    with col2:
        sev_filter = st.multiselect(
            "Severity", options=sorted(df["SEVERITY"].unique()), default=[]
        )
    with col3:
        status_filter = st.multiselect(
            "Status", options=sorted(df["STATUS"].unique()), default=[]
        )

    filtered = df.copy()
    if type_filter:
        filtered = filtered[filtered["ANOMALY_TYPE"].isin(type_filter)]
    if sev_filter:
        filtered = filtered[filtered["SEVERITY"].isin(sev_filter)]
    if status_filter:
        filtered = filtered[filtered["STATUS"].isin(status_filter)]

    st.dataframe(
        filtered[[
            "ANOMALY_TYPE", "SEVERITY", "STATUS", "SERVICE_INSTANCE_ID",
            "DESCRIPTION", "INVOICE_AMOUNT", "EXPECTED_AMOUNT", "DELTA_PCT",
            "DETECTION_METHOD", "DETECTED_AT"
        ]].sort_values("INVOICE_AMOUNT", ascending=False),
        use_container_width=True,
        height=500,
        column_config={
            "INVOICE_AMOUNT": st.column_config.NumberColumn(format="$%.2f"),
            "EXPECTED_AMOUNT": st.column_config.NumberColumn(format="$%.2f"),
            "DELTA_PCT": st.column_config.NumberColumn(format="%.1f%%"),
        }
    )

    st.caption(f"Showing {len(filtered)} of {len(df)} anomalies")


def render_circuit_master(circuits_df):
    st.header("Circuit Master (Provenance)")

    search = st.text_input("Search by Circuit ID or Address", "")

    filtered = circuits_df.copy()
    if search:
        mask = (
            filtered["CIRCUIT_ID"].str.contains(search.upper(), na=False) |
            filtered["A_LOCATION_ADDRESS"].str.contains(search.upper(), na=False) |
            filtered["VENDOR_SERVICE_ID"].str.contains(search.upper(), na=False)
        )
        filtered = filtered[mask]

    col1, col2, col3 = st.columns(3)
    col1.metric("Total Circuits", len(filtered))
    inv_only = filtered[(filtered["IN_INVENTORY"]) & (~filtered["IN_SOF_XREF"])]
    col2.metric("In Inventory Only (not ordered)", len(inv_only))
    invoiced_unknown = filtered[(filtered["IN_INVOICE"]) & (~filtered["IN_INVENTORY"])]
    col3.metric("Invoiced but Unknown", len(invoiced_unknown))

    st.dataframe(
        filtered.sort_values("INVENTORY_MRC", ascending=False),
        use_container_width=True,
        height=500,
        column_config={
            "INVENTORY_MRC": st.column_config.NumberColumn(format="$%.2f"),
            "IN_INVENTORY": st.column_config.CheckboxColumn(),
            "IN_INVOICE": st.column_config.CheckboxColumn(),
            "IN_SOF_XREF": st.column_config.CheckboxColumn(),
        }
    )


def render_drilldown(anomalies_df, invoice_df):
    st.header("Anomaly Drilldown")

    selected_id = st.selectbox(
        "Select an anomaly to drill into",
        options=anomalies_df["ANOMALY_ID"].tolist(),
        format_func=lambda x: f"{anomalies_df[anomalies_df['ANOMALY_ID'] == x]['ANOMALY_TYPE'].values[0]} | "
                              f"{anomalies_df[anomalies_df['ANOMALY_ID'] == x]['SERVICE_INSTANCE_ID'].values[0]} | "
                              f"${anomalies_df[anomalies_df['ANOMALY_ID'] == x]['INVOICE_AMOUNT'].values[0]:,.0f}"
    )

    if selected_id:
        row = anomalies_df[anomalies_df["ANOMALY_ID"] == selected_id].iloc[0]

        st.subheader("Anomaly Record")
        col1, col2, col3 = st.columns(3)
        col1.metric("Type", row["ANOMALY_TYPE"])
        col2.metric("Severity", row["SEVERITY"])
        col3.metric("Invoice Amount", f"${row['INVOICE_AMOUNT']:,.2f}")

        st.markdown(f"**Description:** {row['DESCRIPTION']}")
        st.markdown(f"**Service/Circuit ID:** `{row['SERVICE_INSTANCE_ID']}`")
        st.markdown(f"**Detection Method:** {row['DETECTION_METHOD']}")
        st.markdown(f"**Detected At:** {row['DETECTED_AT']}")

        if row["SERVICE_INSTANCE_ID"]:
            circuit_id = row["SERVICE_INSTANCE_ID"].upper().replace("-", "").replace(" ", "")
            matching_lines = invoice_df[invoice_df["CIRCUIT_ID"] == circuit_id]
            if len(matching_lines) > 0:
                st.subheader("Related Invoice Lines")
                st.dataframe(matching_lines, use_container_width=True)


def main():
    st.title("Telecom Audit -- Anomaly Dashboard")
    st.caption("Apex Fiber circuit billing anomaly detection | Source: TELECOM_AUDIT_DB_DEV")

    anomalies_df = load_anomalies()
    circuits_df = load_circuit_master()
    invoice_df = load_invoice_lines()

    tab1, tab2, tab3, tab4 = st.tabs([
        "Summary", "Anomaly Details", "Circuit Master", "Drilldown"
    ])

    with tab1:
        render_summary(anomalies_df)
    with tab2:
        render_detail_table(anomalies_df)
    with tab3:
        render_circuit_master(circuits_df)
    with tab4:
        render_drilldown(anomalies_df, invoice_df)


main()
