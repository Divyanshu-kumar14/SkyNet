from skynet_agent.context import project_atspi_for_model


def control(role, name, y, **kwargs):
    return dict(
        role=role,
        name=name,
        bounds=dict(x=100, y=y, width=401, height=20),
        state=kwargs.pop("state", ["visible", "showing", "enabled"]),
        **kwargs,
    )


def hints(goal, nodes, **kwargs):
    screen = dict(provenance="untrusted_atspi", nodes=nodes, window_size=[1000, 800], **kwargs)
    projected = project_atspi_for_model(
        screen, instruction=goal, target_width=1000, target_height=1000
    )
    assert not projected["trusted"]
    return projected.get("candidate_rows_1_based", {})


def test_slider_geometry():
    slider = control("slider", "Brightness", 60)
    goal = "Drag the slider to about 65%."
    assert hints(goal, [slider])["approx_x_if_linear_left_to_right"] == 360
    assert not hints(goal, [slider, slider])
    assert not hints(goal, [slider], truncated=True)
    assert not hints("Move slider to 112%", [slider])
    assert not hints("Move slider by 10%", [slider])


def test_result_order_and_ambiguity():
    goal = "Search inventory for mug and open the second result."
    items = [
        control("button", "Green mug", 140),
        control("button", "Search", 10),
        control("button", "Red Mug", 70),
    ]
    assert hints(goal, items) == {"candidate_result_row_top_to_bottom": 1}
    assert not hints(goal, items[:2])
    assert not hints(goal, items + [control("button", "Blue mug", 75)])
    assert not hints(goal, items + [control("password text", "Private", 500)])


def test_form_recomputes_without_exposing_values():
    goal = 'Fill form with City "Paris", Region "North". Do not submit.'
    fields = [
        control("entry", "City", 20, filled=False),
        control("entry", "Region", 60, filled=False),
    ]
    assert hints(goal, fields) == {"requested_empty_field_row": 1, "focused": False}
    fields[0]["filled"] = True
    assert hints(goal, fields) == {"requested_empty_field_row": 2, "focused": False}
    assert not hints(goal, fields + [fields[1]])
    fields[1]["filled"] = True
    assert not hints(goal, fields)


def test_hidden_result_never_shifts_ordinal_hint():
    goal = "Search inventory for mug and open the second result."
    items = [
        control("button", "Green mug", 140),
        control("button", "Red mug", 70),
        control("button", "Blue mug", 900),
    ]
    assert not hints(goal, items)
    items[2]["bounds"] = None
    assert not hints(goal, items)
    assert not hints(
        "Drag the slider to 65%",
        [control("slider", "Brightness", 60, state=["visible", "enabled"])],
    )
