
from ortools.constraint_solver import pywrapcp, routing_enums_pb2


def optimize_picking_route(picking_list):
    if not picking_list:
        return []

    # Convert warehouse locations into coordinates.
    # A=1, B=2, C=3, D=4, etc.
    locations = [(0, 0)]  # Packing station

    for item in picking_list:
        aisle_number = ord(item["aisle"].upper()) - ord("A") + 1
        rack = item["rack"]
        locations.append((aisle_number, rack))

    # Calculate Manhattan distances.
    distance_matrix = []

    for x1, y1 in locations:
        row = []
        for x2, y2 in locations:
            distance = abs(x1 - x2) + abs(y1 - y2)
            row.append(distance)
        distance_matrix.append(row)

    manager = pywrapcp.RoutingIndexManager(
        len(distance_matrix), 1, 0
    )

    routing = pywrapcp.RoutingModel(manager)

    def distance_callback(from_index, to_index):
        from_node = manager.IndexToNode(from_index)
        to_node = manager.IndexToNode(to_index)
        return distance_matrix[from_node][to_node]

    transit_callback_index = routing.RegisterTransitCallback(
        distance_callback
    )

    routing.SetArcCostEvaluatorOfAllVehicles(
        transit_callback_index
    )

    search_parameters = (
        pywrapcp.DefaultRoutingSearchParameters()
    )

    search_parameters.first_solution_strategy = (
        routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    )

    solution = routing.SolveWithParameters(search_parameters)

    if solution is None:
        return picking_list

    # Extract the optimized picking sequence.
    index = routing.Start(0)
    optimized_route = []

    while not routing.IsEnd(index):
        node = manager.IndexToNode(index)

        if node != 0:
            optimized_route.append(picking_list[node - 1])

        index = solution.Value(routing.NextVar(index))

    return optimized_route
