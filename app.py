import streamlit as st
from ortools.sat.python import cp_model
import pandas as pd

# ==========================================
# 1. CONFIGURATION
# ==========================================
st.set_page_config(page_title="Atria MCA Scheduler V37 (Strict Faculty Gaps)", layout="wide", page_icon="📅")

TIMINGS = {
    0: '09:00 AM - 10:00 AM',
    1: '10:00 AM - 11:00 AM',
    2: '11:15 AM - 12:15 PM',
    3: '12:15 PM - 01:15 PM',
    # LUNCH BREAK (1:15 - 2:00)
    4: '02:00 PM - 03:00 PM',
    5: '03:00 PM - 04:00 PM'
}
DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
SLOT_KEYS = list(TIMINGS.keys())
MORNING_SLOTS = [0, 1, 2, 3] # Before Lunch
AFTERNOON_SLOTS = [4, 5]     # After Lunch

# Initialize State
if 'sections' not in st.session_state: st.session_state.sections = ['Section A']
if 'faculty' not in st.session_state: st.session_state.faculty = []
if 'subjects' not in st.session_state: st.session_state.subjects = []
if 'lab_groups' not in st.session_state: st.session_state.lab_groups = []
if 'electives' not in st.session_state: st.session_state.electives = []
if 'activities' not in st.session_state: st.session_state.activities = []
if 'unavailable_slots' not in st.session_state: st.session_state.unavailable_slots = [] 
if 'temp_elec_subs' not in st.session_state: st.session_state.temp_elec_subs = []

# ==========================================
# 2. LOGIC CORE
# ==========================================
def generate_schedule(sections, faculty, subjects, lab_groups, electives, activities, unavailable_slots):
    model = cp_model.CpModel()
    solver = cp_model.CpSolver()
    
    # PERFORMANCE TUNING
    solver.parameters.max_time_in_seconds = 30.0 
    solver.parameters.num_search_workers = 8

    # 1. FLATTEN ITEMS
    all_items = []
    
    for s in subjects:
        all_items.append({**s, 'type': 'academic', 'data': s, 'dur': 1})
        
    for lg in lab_groups:
        all_items.append({**lg, 'type': 'lab_group', 'data': lg, 'dur': lg['dur'], 'name': lg['group_name']})
        
    for e in electives:
        all_items.append({**e, 'type': 'elective', 'data': e, 'dur': 1, 'name': e['group_name']})
        
    for a in activities:
        all_items.append({**a, 'type': 'activity', 'data': a, 'dur': a['dur']})

    grid = {}
    penalty_vars = []
    
    # Trackers
    fac_items_tracker = {f: [] for f in faculty}
    subject_first_hour_vars = {} 
    faculty_first_hour_vars = {f: [] for f in faculty}
    
    # Section slot trackers for Gap detection
    section_slot_vars = {sec: {d: {s: [] for s in SLOT_KEYS} for d in range(len(DAYS))} for sec in sections}

    # 2. MERGE LOGIC (Smart Electives & Parallel Labs)
    merged_map = {} 
    
    items_by_key = {}
    for idx, item in enumerate(all_items):
        if item['type'] in ['elective', 'lab_group']:
            key = (item['type'], item['name'])
            if key not in items_by_key: items_by_key[key] = []
            items_by_key[key].append(idx)
    
    for key, indices in items_by_key.items():
        if len(indices) > 1:
            base_idx = indices[0]
            base_item = all_items[base_idx]
            
            # Condition 1: Check "Is Parallel" Flag for Labs
            if base_item['type'] == 'lab_group':
                if not base_item['data'].get('is_parallel', False):
                    continue 
            
            # Condition 2: Check Faculty Signature
            def get_fac_sig(itm):
                if itm['type'] == 'elective':
                    return set([s['fac'] for s in itm['data']['subs']])
                elif itm['type'] == 'lab_group':
                    batch_facs = []
                    for i in range(1, 10):
                        f = itm['data'].get(f'fac_b{i}')
                        if f: batch_facs.append(f)
                    return tuple(batch_facs)
                return None

            base_sig = get_fac_sig(base_item)
            for other_idx in indices[1:]:
                other_item = all_items[other_idx]
                if base_item['type'] == 'lab_group' and not other_item['data'].get('is_parallel', False):
                    continue
                if base_sig == get_fac_sig(other_item):
                    merged_map[other_idx] = base_idx
                    merged_map[base_idx] = base_idx

    # 3. VARIABLES & COST FUNCTION
    for idx, item in enumerate(all_items):
        sec_sub_key = (item['section'], item['name'])
        if sec_sub_key not in subject_first_hour_vars: subject_first_hour_vars[sec_sub_key] = []

        involved_facs = []
        if item['type'] in ['academic', 'activity']:
            if item['data']['fac'] in faculty: involved_facs.append(item['data']['fac'])
        elif item['type'] == 'elective':
            for sub in item['data']['subs']:
                if sub['fac'] in faculty: involved_facs.append(sub['fac'])
        elif item['type'] == 'lab_group':
            for i in range(1, 10):
                b_key = f'fac_b{i}'
                f_name = item['data'].get(b_key)
                if f_name and f_name in faculty: involved_facs.append(f_name)

        for d in range(len(DAYS)):
            max_start = len(SLOT_KEYS) - item['dur']
            for s in range(max_start + 1):
                var = model.NewBoolVar(f"item_{idx}_{d}_{s}")
                grid[(idx, d, s)] = var

                # --- LUNCH PROTECTION ---
                end_s = s + item['dur'] - 1
                starts_morning = (s <= 3)
                ends_morning = (end_s <= 3)
                starts_afternoon = (s >= 4)
                ends_afternoon = (end_s >= 4)
                
                is_safe_morning = starts_morning and ends_morning
                is_safe_afternoon = starts_afternoon and ends_afternoon
                
                if not (is_safe_morning or is_safe_afternoon):
                    model.Add(var == 0)

                # --- STRICT ACTIVITY: No Morning Mon-Fri ---
                if item['type'] == 'activity':
                    if d != 5: # If not Saturday
                        touches_morning = False
                        for dur_offset in range(item['dur']):
                            if (s + dur_offset) in MORNING_SLOTS: touches_morning = True
                        if touches_morning: 
                             model.Add(var == 0) # HARD BLOCK

                # --- TRACKING ---
                for f in involved_facs:
                    fac_items_tracker[f].append({'day': d, 'start': s, 'end': end_s, 'dur': item['dur'], 'type': item['type'], 'var': var, 'idx': idx})
                    if s == 0: faculty_first_hour_vars[f].append(var)
                
                # Track for Student Gap Constraint
                for dur_offset in range(item['dur']):
                    curr_s = s + dur_offset
                    if curr_s in section_slot_vars[item['section']][d]:
                        section_slot_vars[item['section']][d][curr_s].append(var)

                # --- COST LOGIC (Gravity) ---
                if d == 5: # Hate Saturday
                    for _ in range(10000): penalty_vars.append(var)
                
                gravity_cost = s * 10
                if s >= 4: gravity_cost += 50
                for _ in range(gravity_cost): penalty_vars.append(var)

                if s == 0:
                    subject_first_hour_vars[sec_sub_key].append(var)

    # 4. CONSTRAINTS

    # A. Sync Merged
    for follower_idx, leader_idx in merged_map.items():
        if follower_idx != leader_idx:
            for d in range(len(DAYS)):
                for s in range(len(SLOT_KEYS)):
                    if (follower_idx, d, s) in grid and (leader_idx, d, s) in grid:
                        model.Add(grid[(follower_idx, d, s)] == grid[(leader_idx, d, s)])

    # B. Section Integrity
    for sec in sections:
        sec_indices = [i for i, x in enumerate(all_items) if x['section'] == sec]
        for d in range(len(DAYS)):
            for s in range(len(SLOT_KEYS)):
                active_vars_in_sec = []
                for idx in sec_indices:
                    item = all_items[idx]
                    for dur_offset in range(item['dur']):
                        start_slot = s - dur_offset
                        if start_slot >= 0 and (idx, d, start_slot) in grid:
                            active_vars_in_sec.append(grid[(idx, d, start_slot)])
                model.Add(sum(active_vars_in_sec) <= 1)

    # C. Faculty Integrity
    all_faculty = set(faculty)
    for d in range(len(DAYS)):
        for s in range(len(SLOT_KEYS)):
            fac_usage = {f: [] for f in all_faculty}
            for idx, item in enumerate(all_items):
                if idx in merged_map and merged_map[idx] != idx: continue 
                for dur_offset in range(item['dur']):
                    start_slot = s - dur_offset
                    if start_slot >= 0 and (idx, d, start_slot) in grid:
                        involved = []
                        if item['type'] in ['academic', 'activity']:
                            if item['data']['fac'] in faculty: involved.append(item['data']['fac'])
                        elif item['type'] == 'elective':
                            for sub in item['data']['subs']: 
                                if sub['fac'] in faculty: involved.append(sub['fac'])
                        elif item['type'] == 'lab_group':
                            for i in range(1, 10):
                                f_name = item['data'].get(f'fac_b{i}')
                                if f_name and f_name in faculty: involved.append(f_name)
                        for f in involved:
                            if f in fac_usage: fac_usage[f].append(grid[(idx, d, start_slot)])
            for f in all_faculty: model.Add(sum(fac_usage[f]) <= 1)

    # D. Frequency
    for idx, item in enumerate(all_items):
        model.Add(sum(grid[(idx, d, s)] for d in range(len(DAYS)) for s in range(len(SLOT_KEYS)) if (idx, d, s) in grid) == item['sessions'])

    # E. 1st Hour Diversity
    for key, vars_list in subject_first_hour_vars.items():
        if vars_list: model.Add(sum(vars_list) <= 2)
    for f in all_faculty:
        if faculty_first_hour_vars[f]: model.Add(sum(faculty_first_hour_vars[f]) <= 2)

    # F. Blocked Slots
    for block in unavailable_slots:
        b_fac = block['fac'].strip()
        b_day, b_slot = block['day'], block['slot']
        for idx, item in enumerate(all_items):
            is_involved = False
            involved_list = []
            if item['type'] in ['academic', 'activity']: involved_list.append(item['data']['fac'])
            elif item['type'] == 'elective': 
                for sub in item['data']['subs']: involved_list.append(sub['fac'])
            elif item['type'] == 'lab_group':
                for i in range(1, 10):
                    f = item['data'].get(f'fac_b{i}')
                    if f: involved_list.append(f)
            
            for f_name in involved_list:
                if f_name and f_name.strip() == b_fac: is_involved = True
            
            if is_involved:
                max_start = len(SLOT_KEYS) - item['dur']
                for s in range(max_start + 1):
                    if s <= b_slot < s + item['dur']:
                        if (idx, b_day, s) in grid: model.Add(grid[(idx, b_day, s)] == 0)

    # G. Max Daily Classes (4)
    for f in all_faculty:
        f_items = fac_items_tracker[f]
        for d in range(len(DAYS)):
            academic_vars = [x['var'] for x in f_items if x['day'] == d and x['type'] != 'activity']
            if academic_vars: model.Add(sum(academic_vars) <= 4)

    # H. No Student Gaps (Soft Constraint)
    # We use Penalty instead of Hard Constraint to prevent conflicts with Faculty spacing
    for sec in sections:
        for d in range(len(DAYS)):
            for s in range(len(SLOT_KEYS) - 1): 
                if s == 3: continue 
                vars_current = section_slot_vars[sec][d][s]
                vars_next = section_slot_vars[sec][d][s+1]
                if vars_current and vars_next:
                    is_curr_occupied = model.NewBoolVar(f'occupied_{sec}_{d}_{s}')
                    is_next_occupied = model.NewBoolVar(f'occupied_{sec}_{d}_{s+1}')
                    model.Add(sum(vars_current) >= 1).OnlyEnforceIf(is_curr_occupied)
                    model.Add(sum(vars_current) == 0).OnlyEnforceIf(is_curr_occupied.Not())
                    model.Add(sum(vars_next) >= 1).OnlyEnforceIf(is_next_occupied)
                    model.Add(sum(vars_next) == 0).OnlyEnforceIf(is_next_occupied.Not())
                    is_gap = model.NewBoolVar(f'gap_{sec}_{d}_{s}')
                    model.AddBoolAnd([is_curr_occupied.Not(), is_next_occupied]).OnlyEnforceIf(is_gap)
                    
                    # Heavy Penalty (not Hard Constraint)
                    for _ in range(5000): penalty_vars.append(is_gap)

    # =========================================================
    # I. STRICT NO CONTINUOUS CLASSES FOR FACULTY (HARD)
    # =========================================================
    for f in all_faculty:
        f_items = fac_items_tracker[f]
        for d in range(len(DAYS)):
            day_items = [x for x in f_items if x['day'] == d]
            
            # Pairwise check for every item assigned to this faculty on this day
            for i1 in range(len(day_items)):
                for i2 in range(len(day_items)):
                    if i1 == i2: continue
                    
                    item_a = day_items[i1]
                    item_b = day_items[i2]
                    
                    # LOGIC: If Item A Ends at 'S' and Item B Starts at 'S+1',
                    # This creates a continuous block. We FORBID THIS.
                    if item_a['end'] + 1 == item_b['start']:
                         model.Add(item_a['var'] + item_b['var'] <= 1)

    # SOLVE
    model.Minimize(sum(penalty_vars))
    status = solver.Solve(model)
    
    if status in [cp_model.OPTIMAL, cp_model.FEASIBLE]:
        results = {}
        for sec in sections:
            display_grid = [['' for _ in SLOT_KEYS] for _ in DAYS]
            sec_indices = [i for i, x in enumerate(all_items) if x['section'] == sec]
            
            for idx in sec_indices:
                item = all_items[idx]
                for d in range(len(DAYS)):
                    for s in range(len(SLOT_KEYS)):
                        if (idx, d, s) in grid and solver.Value(grid[(idx, d, s)]):
                            if item['type'] == 'elective':
                                subs = "/".join([s['name'] for s in item['data']['subs']])
                                merge_tag = " [Global]" if idx in merged_map else ""
                                label = f"★ {item['name']}{merge_tag}\n[{subs}]"
                            elif item['type'] == 'lab_group':
                                batch_str_list = []
                                for i in range(1, 10):
                                    f = item['data'].get(f'fac_b{i}')
                                    if f: batch_str_list.append(f"B{i}:{f}")
                                batch_str = ", ".join(batch_str_list)
                                merge_tag = " [Parallel]" if idx in merged_map else ""
                                label = f"🔬 {item['name']}{merge_tag}\n({batch_str})"
                            elif item['type'] == 'activity':
                                label = f"🛑 {item['name']}"
                            else:
                                label = f"{item['name']}\n({item['data']['fac']})"
                            
                            for dur in range(item['dur']):
                                if s + dur < len(SLOT_KEYS):
                                    display_grid[d][s+dur] = label
            
            results[sec] = pd.DataFrame(display_grid, index=DAYS, columns=[TIMINGS[i] for i in sorted(TIMINGS.keys())])
        return results
    else:
        st.error("❌ **Infeasible Solution!**")
        st.warning("The 'Strict Faculty Gap' rule is preventing a schedule. Try: \n1. Adding more faculty for common subjects.\n2. Allowing Activities in the morning.\n3. Reducing subject frequency.")
    return None

# ==========================================
# 3. UI
# ==========================================
st.sidebar.title("🛠 Atria Scheduler")

with st.sidebar.expander("📂 Manage Sections", expanded=True):
    new_sec = st.text_input("New Section Name", key="new_sec_input")
    if st.button("Add Section", key="btn_add_sec"):
        if new_sec and new_sec not in st.session_state.sections:
            st.session_state.sections.append(new_sec); st.rerun()
    st.write("Active:")
    for s in st.session_state.sections:
        c1, c2 = st.columns([3,1])
        c1.text(s)
        if len(st.session_state.sections) > 1 and c2.button("X", key=f"del_sec_{s}"):
            st.session_state.sections.remove(s); st.rerun()

if st.sidebar.button("⚠️ Reset All Data"):
    st.session_state.clear(); st.rerun()

tab_fac, tab_sub, tab_lab, tab_elec, tab_act = st.sidebar.tabs(["Faculty", "Subjects", "Labs", "Electives", "Activities"])

with tab_fac:
    st.write("**Manage Faculty**")
    new_f = st.text_input("Name", key="new_fac_input")
    if st.button("Add Manual", key="btn_add_fac"):
        if new_f and new_f not in st.session_state.faculty:
            st.session_state.faculty.append(new_f); st.rerun()

    st.write("**Bulk Import**")
    uploaded_file = st.file_uploader("Upload CSV/Excel", type=['xlsx', 'csv'], key="fac_upload")
    if uploaded_file:
        try:
            uploaded_file.seek(0)
            if uploaded_file.name.endswith('csv'): df = pd.read_csv(uploaded_file)
            else: df = pd.read_excel(uploaded_file)
            if 'Name' in df.columns: col = df['Name']
            else: col = df.iloc[:, 0]
            names = col.dropna().tolist()
            if st.button(f"Import {len(names)} Names", key="btn_import"):
                for n in names:
                    if str(n).strip() not in st.session_state.faculty: st.session_state.faculty.append(str(n).strip())
                st.rerun()
        except: st.error("Error")
    
    st.divider()
    st.write("🛑 **Block Slots**")
    if st.session_state.faculty:
        with st.expander("Add Constraint"):
            b_fac = st.selectbox("Faculty", st.session_state.faculty, key="block_fac")
            b_day = st.selectbox("Day", DAYS, key="block_day")
            b_time = st.selectbox("Slot", list(TIMINGS.values()), key="block_time")
            if st.button("Block", key="btn_block"):
                d_idx = DAYS.index(b_day)
                s_idx = list(TIMINGS.keys())[list(TIMINGS.values()).index(b_time)]
                st.session_state.unavailable_slots.append({'fac': b_fac, 'day': d_idx, 'slot': s_idx, 'desc': f"{b_day} {b_time}"})
                st.rerun()
        if st.session_state.unavailable_slots:
            for i, u in enumerate(st.session_state.unavailable_slots):
                c1, c2 = st.columns([3,1])
                c1.text(f"{u['fac']}: {u['desc']}")
                if c2.button("X", key=f"del_blk_{i}"): st.session_state.unavailable_slots.pop(i); st.rerun()

with tab_sub:
    with st.form("add_s"):
        sec = st.selectbox("For Section", st.session_state.sections, key="sub_sec")
        n = st.text_input("Subject", key="sub_name")
        f = st.selectbox("Fac", ["Select"]+st.session_state.faculty, key="sub_fac")
        c = st.slider("Sessions", 1,5,4, key="sub_sess")
        if st.form_submit_button("Add"):
            st.session_state.subjects.append({'section': sec, 'name':n, 'fac':f, 'sessions':c}); st.rerun()
    if st.button("Clear Subjects", key="clr_sub"): st.session_state.subjects = []; st.rerun()
    if st.session_state.subjects:
        st.dataframe(pd.DataFrame(st.session_state.subjects))

with tab_lab:
    st.info("Parallel Labs / Batches")
    with st.expander("📂 Bulk Import Labs (Excel/CSV)"):
        st.caption("Cols: 'Section', 'Lab Name', 'Sessions', 'Duration', 'Batch 1', 'Batch 2' ... 'Batch N', 'Is Parallel'")
        lab_file = st.file_uploader("Upload Labs", key="lab_up")
        if lab_file:
            try:
                lab_file.seek(0)
                if lab_file.name.endswith('csv'): ldf = pd.read_csv(lab_file)
                else: ldf = pd.read_excel(lab_file)
                ldf.columns = [c.strip().lower().replace(' ', '_') for c in ldf.columns]
                if st.button(f"Import {len(ldf)} Labs", key="btn_imp_lab"):
                    count = 0
                    for _, row in ldf.iterrows():
                        sec_val = row.get('section', 'Section A')
                        name_val = row.get('lab_name', 'Unknown Lab')
                        sess_val = int(row.get('sessions', 1))
                        dur_val = int(row.get('duration', 2))
                        is_par = str(row.get('is_parallel', 'False')).lower() in ['true', 'yes', '1']
                        lab_data = {'section': sec_val, 'group_name': name_val, 'sessions': sess_val, 'dur': dur_val, 'is_parallel': is_par}
                        for i in range(1, 10):
                            b_val = str(row.get(f'batch_{i}', '')).strip()
                            if b_val.lower() not in ['nan', 'none', '']: lab_data[f'fac_b{i}'] = b_val
                        st.session_state.lab_groups.append(lab_data)
                        count += 1
                    st.success(f"Imported {count} Labs!"); st.rerun()
            except Exception as e: st.error(f"Error: {e}")

    mode_lab = st.radio("Mode", ["Add Manual", "Delete"], key="l_mode", horizontal=True)
    if mode_lab == "Add Manual":
        with st.expander("Add Lab Session", expanded=True):
            is_par = st.checkbox("Is this an Elective Lab? (Run Parallel across all sections)", key="l_par")
            if not is_par: sec = st.selectbox("Section", st.session_state.sections, key="ls_add")
            else: st.caption("Will apply to: " + ", ".join(st.session_state.sections))
            lg_name = st.text_input("Lab Name", key="lg_name_add")
            c1, c2 = st.columns(2)
            lg_sess = c1.slider("Sessions/Week", 1, 3, 1, key="lgs_add")
            lg_dur = c2.slider("Duration (Hrs)", 1, 4, 2, key="lgd_add")
            num_batches = st.number_input("Number of Batches", min_value=1, max_value=6, value=3, key="num_batches_ui")
            batch_facs = {}
            cols = st.columns(num_batches)
            for i in range(num_batches):
                with cols[i]:
                    f_sel = st.selectbox(f"Batch {i+1} Fac", ["Select"]+st.session_state.faculty, key=f"fb_dynamic_{i}")
                    if f_sel != "Select": batch_facs[f'fac_b{i+1}'] = f_sel

            if st.button("Save Lab Session", key="btn_save_lab"):
                if lg_name and batch_facs:
                    target_sections = st.session_state.sections if is_par else [sec]
                    for s_target in target_sections:
                        new_lab = {'section': s_target, 'group_name': lg_name, 'sessions': lg_sess, 'dur': lg_dur, 'is_parallel': is_par}
                        new_lab.update(batch_facs)
                        st.session_state.lab_groups.append(new_lab)
                    st.rerun()
                else: st.error("Please select at least one faculty and enter a lab name.")
    else:
        if st.session_state.lab_groups:
            for i, lg in enumerate(st.session_state.lab_groups):
                par_txt = " [PARALLEL]" if lg.get('is_parallel') else ""
                batch_count = sum(1 for k in lg.keys() if k.startswith('fac_b'))
                st.write(f"**[{lg['section']}] {lg['group_name']}** ({batch_count} Batches){par_txt}"); 
                if st.button(f"Del {lg['group_name']}", key=f"del_lg_{i}"): 
                    st.session_state.lab_groups.pop(i); st.rerun()

with tab_elec:
    st.info("Elective Groups")
    mode_elec = st.radio("Mode", ["Add New", "Delete"], key="e_mode", horizontal=True)
    if mode_elec == "Add New":
        with st.expander("Add New Group", expanded=True):
            is_global = st.checkbox("Apply to ALL Sections (Global Elective)?", key="e_glob")
            if not is_global: sec = st.selectbox("Section", st.session_state.sections, key="es_add")
            else: st.caption("Will be added to: " + ", ".join(st.session_state.sections))
            gn = st.text_input("Group Name", key="egn_add")
            gs = st.slider("Sess", 1,4,3, key="egs_add")
            c1,c2 = st.columns(2)
            sn = c1.text_input("Subj", key="esn_add")
            sf = c2.selectbox("Fac", ["Select"]+st.session_state.faculty, key="esf_add")
            if st.button("Add Sub-Subject", key="btn_add_subelec"):
                if sn and sf!="Select": st.session_state.temp_elec_subs.append({'name':sn, 'fac':sf})
            for s in st.session_state.temp_elec_subs: st.caption(f"- {s['name']} ({s['fac']})")
            if st.button("Save Elective Group", key="btn_save_elec"):
                if is_global:
                    for s_name in st.session_state.sections:
                        st.session_state.electives.append({'section': s_name, 'group_name': gn, 'sessions': gs, 'subs': list(st.session_state.temp_elec_subs)})
                else: st.session_state.electives.append({'section': sec, 'group_name':gn, 'sessions':gs, 'subs':st.session_state.temp_elec_subs})
                st.session_state.temp_elec_subs=[]; st.rerun()
    else:
        if st.session_state.electives:
            for i, el in enumerate(st.session_state.electives):
                st.write(f"**[{el['section']}] {el['group_name']}**"); 
                if st.button(f"Del {el['group_name']}", key=f"del_el_{i}"): 
                    st.session_state.electives.pop(i); st.rerun()

with tab_act:
    with st.form("add_a"):
        sec = st.selectbox("For Section", st.session_state.sections, key="as")
        n = st.selectbox("Type", ["Mentoring", "Library", "Skill Dev", "Project", "Other"])
        f = st.selectbox("Fac", ["No Faculty"]+st.session_state.faculty, key="af")
        d = st.slider("Dur", 1,3,1, key="ad")
        c = st.slider("Freq", 1,3,1, key="ac")
        if st.form_submit_button("Add"):
            st.session_state.activities.append({'section': sec, 'name':n, 'fac':f, 'sessions':c, 'dur':d}); st.rerun()
    if st.button("Clear Acts", key="clr_act"): st.session_state.activities = []; st.rerun()

st.title("🎓 Atria MCA Scheduler")

if st.button("🚀 Generate Schedule (All Sections)", type="primary", use_container_width=True):
    with st.spinner("Solving..."):
        results = generate_schedule(st.session_state.sections, st.session_state.faculty, st.session_state.subjects, st.session_state.lab_groups, st.session_state.electives, st.session_state.activities, st.session_state.unavailable_slots)
        
        if results:
            st.success("Success!")
            res_tabs = st.tabs(st.session_state.sections)
            for idx, sec in enumerate(st.session_state.sections):
                with res_tabs[idx]:
                    st.subheader(f"Timetable: {sec}")
                    df = results[sec]
                    st.dataframe(df, height=600)
                    st.download_button(f"Download {sec} CSV", df.to_csv().encode('utf-8'), f"{sec}_schedule.csv", "text/csv")