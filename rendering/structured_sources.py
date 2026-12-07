"""Retained structured-source panels. The Reader never calls external endpoints."""
import pandas as pd
import streamlit as st

def _table(frame,columns,key):
    if not isinstance(frame,pd.DataFrame) or frame.empty:return
    data=frame[[c for c in columns if c in frame]].copy()
    st.dataframe(data,use_container_width=True,hide_index=True,key=key)

def render_grid_operations(payload):
    from loaders.grid_operations_api import eia_daily
    tables=(payload or {}).get('tables',{});region=tables.get('eia930_region',pd.DataFrame());load=tables.get('ercot_load',pd.DataFrame())
    if not any(isinstance(f,pd.DataFrame) and not f.empty for f in tables.values()):return
    st.subheader('Observed grid operations')
    if not region.empty:
        daily=eia_daily(region);daily=daily.loc[daily['type'].eq('D')].copy() if not daily.empty else daily
        if not daily.empty:
            daily['date']=pd.to_datetime(daily.date);daily['peak_hourly']=pd.to_numeric(daily.peak_hourly,errors='coerce')
            st.caption('EIA-930 · daily observed peak demand by balancing authority (UTC)')
            chosen=st.selectbox('Balancing authority',sorted(daily.respondent.unique()),key='eia930_ba')
            data=daily.loc[daily.respondent.eq(chosen)].sort_values('date').tail(90)
            st.line_chart(data.set_index('date')['peak_hourly']);_table(data.tail(14),['date','unit','peak_hourly','mean_hourly','observed_hours','complete_day'],'eia930_days')
    if not load.empty:
        st.caption('ERCOT · actual system and weather-zone load, MW')
        a=load.copy();a['value']=pd.to_numeric(a.value,errors='coerce');a=a.loc[a.operatingday.eq(a.operatingday.max())];_table(a.groupby(['operatingday','series','unit'],as_index=False).agg(peak=('value','max'),mean=('value','mean'),hours=('value','count')),['operatingday','series','peak','mean','unit','hours'],'ercot_load_zones')
    for name,title in [('ercot_day_ahead','Day-ahead hub prices'),('ercot_real_time','Real-time hub prices')]:
        f=tables.get(name,pd.DataFrame())
        if f.empty:continue
        f=f.copy();f['value']=pd.to_numeric(f.value,errors='coerce');f=f.loc[f.deliverydate.eq(f.deliverydate.max())]
        st.caption('ERCOT · '+title+' · USD/MWh')
        _table(f.groupby(['deliverydate','series','unit'],as_index=False).agg(mean=('value','mean'),minimum=('value','min'),maximum=('value','max'),observations=('value','count')),['deliverydate','series','mean','minimum','maximum','observations','unit'],name+'_summary')
    with st.expander('Source observations'):
        for name in ('eia930_fuel','eia930_subregion','eia930_interchange','ercot_load','ercot_day_ahead','ercot_real_time'):
            f=tables.get(name,pd.DataFrame())
            if f.empty:continue
            st.caption(name.replace('_',' '));_table(f.tail(200),[c for c in f if c!='retrieved_at'],name+'_raw')

def render_water_observations(payload):
    tables=(payload or {}).get('tables',{});usgs=tables.get('usgs_water',pd.DataFrame());permits=tables.get('epa_permits',pd.DataFrame());charts=tables.get('epa_discharge_charts',pd.DataFrame())
    if usgs.empty and permits.empty and charts.empty:return
    st.subheader('Monitored water conditions and discharge permits')
    if not usgs.empty:
        latest=usgs.sort_values('time').drop_duplicates(['time_series_id','parameter','statistic','unit'],keep='last')
        latest=latest.sort_values('time',ascending=False,kind='stable')
        dates=pd.to_datetime(latest['time'],utc=True,errors='coerce').dropna()
        span=f' · observation dates {dates.min().date()} to {dates.max().date()}' if not dates.empty else ''
        st.caption('USGS monitoring stations in selected campus regions · '+str(len(latest))+' latest available series observations, not necessarily current'+span)
        _table(latest,['location_id','station_name','metric','time','value','unit','approval_status','latitude','longitude'],'usgs_water_latest')
    if not permits.empty:
        st.caption('EPA Clean Water Act permit candidates · NAICS 518210 industry screen')
        _table(permits.sort_values('as_of').drop_duplicates('permit_id',keep='last'),['permit_id','facility_name','state','as_of','source_url'],'epa_permit_candidates')
    if not charts.empty:
        st.caption('EPA published flow-monitoring chart records for identified NPDES permits')
        _table(charts.sort_values('end_date').drop_duplicates('permit_id',keep='last'),['permit_id','parameter_code','start_date','end_date','source_url'],'epa_discharge_records')
