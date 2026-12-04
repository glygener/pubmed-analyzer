import pandas as pd
import altair as alt
import streamlit as st

from .base_module import BaseModule
from models import Article

MAX_SLICES = 20  # the tableau20 palette's distinguishable colours


class JournalPieChart(BaseModule):
    def __init__(self):
        self.journals: dict[str, dict[str, int]] = {}

    def process_article(self, article: Article):
        journal = article.journal
        year = article.pub_year
        if journal in self.journals.keys():
            self.journals[journal]["count"] += 1
        else:
            self.journals[journal] = {"count": 1, "year": year}

    def dataframe(_self):
        journals: dict[str, list[str | int]] = {
            "journals": [],
            "count": [],
        }
        for k, v in _self.journals.items():
            journals["journals"].append(k)
            journals["count"].append(v["count"])
        return pd.DataFrame(journals, columns=["journals", "count"]).sort_values(
            "count", ascending=False
        )

    def pie_chart(_self):
        df = _self.dataframe().reset_index(drop=True)
        if df.empty:
            st.info("No journals to show.")
            return
        df["share"] = df["count"] / df["count"].sum() * 100

        # The largest journals get their own slice; the rest share one "Other" slice.
        top_n = len(df)
        if top_n > MAX_SLICES:
            top_n = st.slider(
                "Journals with their own slice",
                5,
                MAX_SLICES,
                10,
                key="journal_pie_top_n",
            )
        slices, rest = df.head(top_n), df.iloc[top_n:]
        other = f"Other ({len(rest)} journals)"
        if not rest.empty:
            slices = pd.concat(
                [
                    slices,
                    pd.DataFrame(
                        {
                            "journals": [other],
                            "count": [rest["count"].sum()],
                            "share": [rest["share"].sum()],
                        }
                    ),
                ],
                ignore_index=True,
            )
        slices["order"] = range(len(slices))  # largest first, "Other" last

        pick = alt.selection_point(name="pick", fields=["journals"])
        chart = (
            alt.Chart(slices)
            .mark_arc()
            .encode(
                theta="count:Q",
                order="order:Q",
                color=alt.Color(
                    "journals:N",
                    title="Journal",
                    sort=list(slices["journals"]),
                    scale=alt.Scale(scheme="tableau20"),
                    legend=alt.Legend(labelLimit=10000),
                ),
                opacity=alt.condition(pick, alt.value(1.0), alt.value(0.35)),
                tooltip=[
                    "journals:N",
                    "count:Q",
                    alt.Tooltip("share:Q", format=".1f", title="% of articles"),
                ],
            )
            .add_params(pick)
        )
        event = st.altair_chart(
            chart, width="stretch", on_select="rerun", key="journal_pie"
        )

        # Every journal, searchable and downloadable from the table's toolbar. Clicking a slice
        # narrows it to that journal, or to all the journals in "Other".
        picked = {p.get("journals") for p in event.selection.get("pick", [])}
        table = (
            rest
            if other in picked
            else df[df["journals"].isin(picked)] if picked else df
        )
        st.dataframe(
            table,
            hide_index=True,
            width="stretch",
            column_config={
                "journals": "Journal",
                "count": "Articles",
                "share": st.column_config.ProgressColumn(
                    "% of articles",
                    format="%.1f%%",
                    min_value=0,
                    max_value=df["share"].max(),
                ),
            },
        )
