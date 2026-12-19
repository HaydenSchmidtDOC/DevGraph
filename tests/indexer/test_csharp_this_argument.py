"""A C# call passing `this` or `base` as an argument (devgraph/indexer/csharp/extractor.py
`_aspnet_routes`): the grammar gives such an argument no named child, which
once raised IndexError and dropped the whole file. Fixture code is fictional."""

from devgraph.indexer.csharp.extractor import extract_csharp_file


def test_this_argument_keeps_the_file():
    source = """\
namespace Shop.Orders;

public class OrderStore
{
    private readonly ILock _lock;

    public void Save()
    {
        _lock.Run(this, () => Flush());
        GC.SuppressFinalize(this);
        Audit.Record(base, "saved");
    }

    private void Flush() { }
}
"""
    result = extract_csharp_file(source, "Orders/OrderStore.cs", "r")
    names = {(n.label, n.name) for n in result.nodes}
    assert ("Class", "OrderStore") in names
    assert ("Function", "Save") in names
    assert ("Function", "Flush") in names


def test_this_argument_beside_a_route():
    source = """\
var app = WebApplication.Create(args);
Registry.Add(this);
app.MapGet("/orders", ListOrders);
app.MapMethods("/orders", new[] { "HEAD" }, ListOrders);

static string ListOrders() => "[]";
"""
    result = extract_csharp_file(source, "Program.cs", "r")
    assert {n.name for n in result.nodes if n.label == "Endpoint"} == {"GET /orders", "HEAD /orders"}
