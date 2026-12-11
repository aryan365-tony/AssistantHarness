$ErrorActionPreference = 'Stop'
$encoding = [Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $encoding
[Console]::OutputEncoding = $encoding
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$walker = [Windows.Automation.TreeWalker]::ControlViewWalker
$elements = @{}
$leafRoles = 'Button','Hyperlink','CheckBox','RadioButton','MenuItem','TabItem','ListItem','TreeItem','Edit','ComboBox','Slider','Spinner','Thumb','Text','HeaderItem','DataItem','Document','Image'

function Get-Patterns($element) {
    foreach ($pattern in $element.GetSupportedPatterns()) {
        $pattern.ProgrammaticName.Split('.')[0] -replace 'Identifiers$',''
    }
}

function Describe($element, $current, $patterns, $id, $parent) {
    $role = $current.ControlType.ProgrammaticName.Split('.')[-1]
    $value = $null
    $editable = $false
    $state = @{}
    if ($current.IsPassword) { $value = '[protected]' }
    elseif ($patterns -contains 'ValuePattern') {
        $valuePattern = $element.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern).Current
        $value = $valuePattern.Value
        $editable = !$valuePattern.IsReadOnly
    }
    elseif ($patterns -contains 'RangeValuePattern') {
        $value = $element.GetCurrentPattern([Windows.Automation.RangeValuePattern]::Pattern).Current.Value
    }
    elseif ($role -in 'Edit','Document' -and $patterns -contains 'TextPattern') {
        $range = $element.GetCurrentPattern([Windows.Automation.TextPattern]::Pattern).DocumentRange
        $readOnly = $range.GetAttributeValue([Windows.Automation.TextPattern]::IsReadOnlyAttribute)
        $editable = $readOnly -is [bool] -and !$readOnly
        if ($editable) { $value = $range.GetText(4001) }
    }
    if ($value -is [string]) { $value = $value.Replace("`r`n", "`n").Replace("`r", "`n") }
    if ($patterns -contains 'TogglePattern') {
        $state.checked = $element.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern).Current.ToggleState.ToString()
    }
    if ($patterns -contains 'ExpandCollapsePattern') {
        $state.expanded = $element.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Current.ExpandCollapseState.ToString()
    }
    if ($patterns -contains 'SelectionItemPattern') {
        $state.selected = $element.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected
    }
    if ($patterns -contains 'ScrollPattern') {
        $scroll = $element.GetCurrentPattern([Windows.Automation.ScrollPattern]::Pattern).Current
        if ($scroll.VerticallyScrollable) { $state.scroll = [Math]::Round($scroll.VerticalScrollPercent, 2) }
    }
    $r = $current.BoundingRectangle
    $bounds = if (!$r.IsEmpty) { @{x=$r.X; y=$r.Y; width=$r.Width; height=$r.Height} }
    $valueHash = $null
    if (!$current.IsPassword -and $null -ne $value -and ([string]$value).Length -le 4000) {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $valueHash = [BitConverter]::ToString($sha.ComputeHash($encoding.GetBytes([string]$value))).Replace('-','').ToLowerInvariant() }
        finally { $sha.Dispose() }
    }
    return @{
        id=$id; role=$role; name=([string]$current.Name -replace '[\r\n]+',' ' -replace '^(.{220}).+$','$1...');
        value=([string]$value -replace '[\r\n]+',' ' -replace '^(.{300}).+$','$1...');
        parent=$parent; enabled=$current.IsEnabled; focused=$current.HasKeyboardFocus;
        password=$current.IsPassword; editable=$editable; bounds=$bounds; patterns=@($patterns); state=$state;
        value_hash=$valueHash; identity=($element.GetRuntimeId() -join ',')
    }
}

function Read-Window($request) {
    $script:elements = @{}
    $root = [Windows.Automation.AutomationElement]::FromHandle([IntPtr]([long]$request.hwnd))
    if (!$root) { throw 'The foreground window is unavailable to UI Automation.' }
    $pending = [Collections.Generic.Queue[object]]::new()
    $pending.Enqueue(@{element=$root; parent=''; depth=0})
    $nodes = [Collections.Generic.List[object]]::new()
    $visited = 0
    $truncated = $false
    while ($pending.Count -gt 0 -and $visited -lt 240 -and $nodes.Count -lt [int]$request.limit) {
        $item = $pending.Dequeue()
        $visited++
        $el = $item.element
        $parent = $item.parent
        try {
            $current = $el.Current
            $role = $current.ControlType.ProgrammaticName.Split('.')[-1]
            $patterns = @(Get-Patterns $el)
            $bounds = $current.BoundingRectangle
            $onscreen = !$current.IsOffscreen -and !$bounds.IsEmpty -and $bounds.Width -gt 0 -and $bounds.Height -gt 0
            if ($item.depth -eq 0 -or $current.HasKeyboardFocus -or ($onscreen -and ($role -in $leafRoles -or $current.Name -or $patterns.Count))) {
                $id = [string]($nodes.Count + 1)
                $node = Describe $el $current $patterns $id $parent
                $nodes.Add($node)
                $script:elements[$id] = @{element=$el; runtime=$node.identity; name=$current.Name;
                                          role=$current.ControlType.ProgrammaticName}
                $parent = $id
            }
            if ($item.depth -lt 18) {
                $child = $walker.GetFirstChild($el)
                while ($child -and $pending.Count -lt 240) {
                    $pending.Enqueue(@{element=$child; parent=$parent; depth=($item.depth+1)})
                    $child = $walker.GetNextSibling($child)
                }
                if ($child) { $truncated = $true }
            } else { $truncated = $true }
        } catch [Windows.Automation.ElementNotAvailableException] { continue }
    }
    return @{nodes=$nodes.ToArray(); truncated=($truncated -or $pending.Count -gt 0)}
}

function Invoke-Element($request) {
    $saved = $elements[[string]$request.id]
    if (!$saved) { throw 'This element is stale. Observe the foreground window again.' }
    $el = $saved.element
    if (($el.GetRuntimeId() -join ',') -ne $saved.runtime) { throw 'The target element has changed.' }
    $current = $el.Current
    if ($current.Name -cne $saved.name -or $current.ControlType.ProgrammaticName -cne $saved.role) {
        throw 'The target label or control type changed. Observe again before acting.'
    }
    if (!$current.IsEnabled) { throw 'The target element is disabled.' }
    if ($current.IsOffscreen -and $request.action -ne 'scroll_into_view') { throw 'The target element is offscreen.' }
    $patterns = @(Get-Patterns $el)
    $action = $request.action
    if ($action -eq 'click') {
        if ($patterns -contains 'InvokePattern') { $action = 'invoke' }
        elseif ($patterns -contains 'SelectionItemPattern') { $action = 'select' }
        elseif ($patterns -contains 'TogglePattern') { $action = 'toggle' }
        elseif ($patterns -contains 'ExpandCollapsePattern') { $action = 'expand' }
    }
    switch ($action) {
        'invoke' { $el.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke() }
        'select' { $el.GetCurrentPattern([Windows.Automation.SelectionItemPattern]::Pattern).Select() }
        'toggle' { $el.GetCurrentPattern([Windows.Automation.TogglePattern]::Pattern).Toggle() }
        'expand' { $el.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Expand() }
        'collapse' { $el.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Collapse() }
        'focus' { $el.SetFocus() }
        'type' {
            if ($patterns -contains 'ValuePattern') {
                $pattern = $el.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
                if ($pattern.Current.IsReadOnly) { throw 'The target value is read-only.' }
                $pattern.SetValue([string]$request.value)
            } else { return @{method='unsupported'} }
        }
        'click' {
            $point = [Windows.Point]::new(0,0)
            if ($el.TryGetClickablePoint([ref]$point)) {
                return @{method='point'; x=$point.X; y=$point.Y}
            }
            $r = $current.BoundingRectangle
            if (!$r.IsEmpty -and $r.Width -gt 0 -and $r.Height -gt 0) {
                return @{method='point'; x=($r.X+$r.Width/2); y=($r.Y+$r.Height/2)}
            }
            return @{method='unsupported'}
        }
        'scroll_up' { $el.GetCurrentPattern([Windows.Automation.ScrollPattern]::Pattern).Scroll('NoAmount','SmallDecrement') }
        'scroll_down' { $el.GetCurrentPattern([Windows.Automation.ScrollPattern]::Pattern).Scroll('NoAmount','SmallIncrement') }
        'scroll_into_view' { $el.GetCurrentPattern([Windows.Automation.ScrollItemPattern]::Pattern).ScrollIntoView() }
        default { throw 'Unknown accessibility action.' }
    }
    return @{method=$action}
}

function Test-Focus($request) {
    $saved = $elements[[string]$request.id]
    $focused = [Windows.Automation.AutomationElement]::FocusedElement
    return @{focused=($null -ne $saved -and $null -ne $focused -and ($focused.GetRuntimeId() -join ',') -eq $saved.runtime)}
}

while ($null -ne ($line = [Console]::ReadLine())) {
    try {
        $request = ConvertFrom-Json -InputObject $line
        $result = switch ($request.op) {
            'snapshot' { Read-Window $request }
            'act' { Invoke-Element $request }
            'focus_check' { Test-Focus $request }
            'ping' { @{ready=$true} }
            default { throw 'Unknown desktop worker operation.' }
        }
        $response = @{ok=$true; result=$result}
    } catch { $response = @{ok=$false; error=[string]$_.Exception.Message} }
    [Console]::WriteLine((ConvertTo-Json -InputObject $response -Depth 8 -Compress))
}
