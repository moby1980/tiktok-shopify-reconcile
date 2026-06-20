import unittest
from unittest.mock import MagicMock, patch

from tiktok_shopify_reconcile.shipping_shopify import (
    FULFILLMENT_CREATE_MUTATION,
    ShopifyPushResult,
    _build_fulfillment_groups,
    push_tracking_to_shopify,
)


class TestShippingShopify(unittest.TestCase):
    def test_fulfillment_create_mutation_uses_fulfillment_input(self):
        self.assertIn("FulfillmentInput!", FULFILLMENT_CREATE_MUTATION)
        self.assertNotIn("FulfillmentV2Input", FULFILLMENT_CREATE_MUTATION)

    def test_build_fulfillment_groups_open(self):
        order = {
            "fulfillmentOrders": {
                "nodes": [
                    {
                        "id": "gid://shopify/FulfillmentOrder/1",
                        "status": "OPEN",
                        "lineItems": {
                            "nodes": [
                                {"id": "gid://shopify/FulfillmentOrderLineItem/1", "remainingQuantity": 2}
                            ]
                        },
                    }
                ]
            }
        }
        groups = _build_fulfillment_groups(order)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["fulfillmentOrderId"], "gid://shopify/FulfillmentOrder/1")
        self.assertEqual(groups[0]["fulfillmentOrderLineItems"][0]["quantity"], 2)

    @patch("tiktok_shopify_reconcile.shipping_shopify.credentials_from_env")
    @patch("tiktok_shopify_reconcile.shipping_shopify.admin_graphql")
    def test_push_creates_fulfillment(self, mock_gql, mock_creds):
        mock_creds.return_value = MagicMock(shop="test.myshopify.com", access_token="tok")

        def side_effect(creds, query, variables=None):
            if "ShippingOrderFulfillmentState" in query:
                return {
                    "data": {
                        "order": {
                            "displayFulfillmentStatus": "UNFULFILLED",
                            "fulfillments": [],
                            "fulfillmentOrders": {
                                "nodes": [
                                    {
                                        "id": "gid://shopify/FulfillmentOrder/9",
                                        "status": "OPEN",
                                        "lineItems": {
                                            "nodes": [
                                                {
                                                    "id": "gid://shopify/FulfillmentOrderLineItem/9",
                                                    "remainingQuantity": 1,
                                                }
                                            ]
                                        },
                                    }
                                ]
                            },
                        }
                    }
                }
            return {
                "data": {
                    "fulfillmentCreate": {
                        "fulfillment": {"id": "gid://shopify/Fulfillment/1", "status": "SUCCESS"},
                        "userErrors": [],
                    }
                }
            }

        mock_gql.side_effect = side_effect
        res = push_tracking_to_shopify(12345, "660450686")
        self.assertTrue(res.success)
        self.assertIn("Fulfillment creato", res.message)

    @patch("tiktok_shopify_reconcile.shipping_shopify.credentials_from_env")
    @patch("tiktok_shopify_reconcile.shipping_shopify.admin_graphql")
    def test_push_already_present(self, mock_gql, mock_creds):
        mock_creds.return_value = MagicMock()
        mock_gql.return_value = {
            "data": {
                "order": {
                    "fulfillments": [
                        {
                            "id": "gid://shopify/Fulfillment/1",
                            "trackingInfo": [{"number": "660450686", "company": "GLS"}],
                        }
                    ],
                    "fulfillmentOrders": {"nodes": []},
                }
            }
        }
        res = push_tracking_to_shopify(1, "660450686")
        self.assertTrue(res.success)
        self.assertTrue(res.already_pushed)


if __name__ == "__main__":
    unittest.main()
