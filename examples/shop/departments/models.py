from dataclasses import dataclass


@dataclass
class Cart:
    quantity: int = 0


@dataclass
class Customer:
    name: str
    cart: Cart
